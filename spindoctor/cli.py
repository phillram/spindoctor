"""SpinDoctor CLI — Hyperspin arcade library manager."""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sys
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Optional

# Switch Windows stdio to UTF-8 before Rich's Console is constructed below —
# otherwise the cp1252 default codepage can't encode the tree glyphs (✓ ⚠ ✗)
# that `doctor` and other commands print, and the frozen exe crashes mid-render.
from ._compat import console_file, enable_windows_utf8_console  # noqa: E402

enable_windows_utf8_console()

import click
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from . import __app_name__, __version__
from .config import (
    ROM_EXTENSIONS,
    Config, ConfigUnreadableError, MEDIA_TYPES, PATH_SETTINGS, SECRET_SETTINGS, get_game_override,
    get_systems, load_config, rom_extensions_of, save_config,
)
from .database import GameEntry, HyperspinDatabase, load_database
from ._utils import _WIN_FILENAME_FORBIDDEN, atomic_write_bytes, unique_path, win_safe_folder, win_safe_stem
from ._text import read_editable_text, write_windows_text
from .setting_info import BY_KEY, key_help, kind_of
from .backup import find_sidecars as _find_sidecars, is_sidecar_of as _is_sidecar_of
from .wheel_start import MODES as WHEEL_START_MODES

if TYPE_CHECKING:
    from .audit import SystemAuditResult

console = Console(soft_wrap=True, file=console_file("stdout"))
err_console = Console(stderr=True, soft_wrap=True, file=console_file("stderr"))


def _make_progress(*, bar=True, count=False, elapsed=False, bold=False, **kwargs):
    """Build a spinner + description Rich ``Progress`` that disables Live in non-tty mode.

    ``bar``/``count``/``elapsed`` append a bar, a ``done/total`` counter and an
    elapsed clock. ``rich.progress`` is imported here so commands that never
    show progress don't pay for it at startup.

    Rich's Live display emits ANSI cursor-control sequences and
    carriage-return-terminated progress updates. When stdout is a pipe
    (e.g. spawned from the SpinDoctor GUI's ``_run_cli``), those codes
    can leave the reader's ``for line in proc.stdout`` iterator waiting
    on a newline that never arrives, which leaves the GUI stuck in the
    "running" state long after the subprocess has exited. Disabling
    Progress in pipe mode skips the Live render — Rich still emits
    one-shot ``console.print`` lines via the callbacks below, which
    flush cleanly through pipes.

    TTY users see no change. ``--apply`` callers piping output to a
    file or the GUI Output panel get clean, newline-terminated lines.
    The GUI also asks for a line of progress now and then
    (``SPINDOCTOR_PROGRESS=lines``), or hours of copying would show nothing.
    """
    from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

    if os.environ.get("SPINDOCTOR_PROGRESS") == "lines" and not sys.stdout.isatty():
        from ._progress import LineProgress as Progress
    columns = [SpinnerColumn(), TextColumn("[bold]{task.description}" if bold else "{task.description}")]
    if bar:
        columns.append(BarColumn())
    if count:
        columns.append(TextColumn("{task.completed}/{task.total}"))
    if elapsed:
        columns.append(TimeElapsedColumn())
    kwargs.setdefault("disable", not sys.stdout.isatty())
    kwargs.setdefault("console", console)
    return Progress(*columns, **kwargs)


# ─── shared helpers ───────────────────────────────────────────────────────────

def _cfg() -> Config:
    return load_config()


_WHEELS_SKIPPED = "spindoctor.wheels_skipped"


def _wheels_skipped() -> int:
    """How many wheels :func:`_resolve_systems` left out as unreadable."""
    ctx = click.get_current_context(silent=True)
    return ctx.meta.get(_WHEELS_SKIPPED, 0) if ctx is not None else 0


def _print_nothing_found(nothing: str, clean: str, unread: int = 0) -> None:
    """The last line of a scan without findings: *clean* only when it checked
    every wheel and file, else *nothing* and how many it didn't check."""
    skipped = [f"{n} {what}(s)" for n, what in ((_wheels_skipped(), "wheel"), (unread, "file")) if n]
    console.print(f"\n[yellow]{nothing}, but {' and '.join(skipped)} weren't checked (named above).[/yellow]"
                  if skipped else f"\n[green]Clean — {clean}[/green]")


def _print_closing_lines(problems, minor=()) -> None:
    """What a check found in all, in lines the GUI's Preflight check reads back."""
    from ._findings import CLEAN, PROBLEMS, closing_lines

    console.print()
    for line in closing_lines(problems, minor):
        style = "green" if line == CLEAN else "red" if line.startswith(PROBLEMS) else "yellow"
        console.print(f"[{style}]{escape(line)}[/{style}]", highlight=False)


def _resolve_systems(config: Config, system: Optional[str], all_systems: bool,
                     *, with_main_menu: bool = False, own_games: bool = False) -> list[str]:
    # Synthetic wheels (Favorites, Recently Played, Most Played) are generated
    # from source systems — they have no ROMs of their own, their media is
    # mirrored by SpinDoctor, and their XML entries have no standalone
    # metadata.  Scraping, auditing, or scanning them wastes API calls and
    # produces meaningless results.
    from ._wheels import systems_with_games
    from .mainmenu import MAIN_MENU_FOLDER
    from .recent import SYNTHETIC_SYSTEM_NAMES

    if all_systems:
        # The Main Menu's entries are wheels, not games: each one looked like a
        # game without a ROM, and was looked up online as one. They do have
        # logos and videos of their own, for commands that match media.
        systems = [s for s in get_systems(config)
                   if with_main_menu or s.casefold() != MAIN_MENU_FOLDER.casefold()]
        if not systems:
            err_console.print("[red]No systems found. Check roms_dir and hyperspin_dir.[/red]")
            sys.exit(1)
        real = [s for s in systems if s not in SYNTHETIC_SYSTEM_NAMES]
        skipped = [s for s in systems if s in SYNTHETIC_SYSTEM_NAMES]
        if own_games:
            # A merged wheel or the Toolkit has no ROM folder either: its games
            # would be looked up again, or removed as games without a ROM.
            real = systems_with_games(config, systems)
            skipped = [s for s in systems if s not in real]
        if skipped:
            console.print(f"[dim]Skipping synthetic wheel(s): {escape(', '.join(sorted(skipped)))}. "
                          "SpinDoctor made them, without games of their own.[/dim]")
        # One damaged database used to stop the whole run with a traceback.
        from .database import unreadable_databases

        broken = unreadable_databases(real, config.databases_dir)
        for name, reason in broken.items():
            err_console.print(
                f"[yellow]Skipping {escape(name)}: its database can't be read. "
                f"Restore it from a backup or fix it in HyperHQ.[/yellow]\n"
                f"[dim]  {escape(reason)}[/dim]"
            )
        ctx = click.get_current_context(silent=True)
        if ctx is not None:
            ctx.meta[_WHEELS_SKIPPED] = len(broken)
        return [s for s in real if s not in broken]
    if system:
        # Windows opens "nes" as "NES", but the settings are kept under "NES".
        system = next((name for name in get_systems(config) if name.casefold() == system.casefold()), system)
        if system in SYNTHETIC_SYSTEM_NAMES:
            err_console.print(
                f"[yellow]'{system}' is a synthetic wheel generated by SpinDoctor.[/yellow]\n"
                f"[yellow]Its media is mirrored from the source system — "
                f"fetch metadata and media for the original console instead.[/yellow]"
            )
            sys.exit(1)
        return [system]
    err_console.print("[red]Specify --system NAME or --all.[/red]")
    sys.exit(1)


def _systems_for_json(*args, **kwargs) -> list[str]:
    """:func:`_resolve_systems` without its notes: only the JSON goes to standard output."""
    with console.capture():
        return _resolve_systems(*args, **kwargs)


def _check_config(config: Config) -> None:
    ok, errors = config.is_valid()
    if not ok:
        for e in errors:
            err_console.print(f"[red]Config error:[/red] {escape(e)}")
        if not config.load_error:
            err_console.print("Run [cyan]spindoctor config set[/cyan] to configure paths.")
        sys.exit(1)


def _checked_cfg() -> Config:
    config = _cfg()
    _check_config(config)
    return config


def _save_system_db(db, config, system_name, output_dir=None) -> Path:
    tmp_dir = config.effective_atomic_tmp_dir
    if output_dir:
        return db.save(
            output_path=Path(output_dir) / "Databases" / system_name / f"{system_name}.xml",
            backup=False, tmp_dir=tmp_dir,
        )
    backup_dir = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
    return db.save(backup=config.backup_before_modify,
                   backup_dir=backup_dir, tmp_dir=tmp_dir)


def _print_dry_run(apply_changes, message="No files will be written."):
    if not apply_changes:
        console.print(
            f"[yellow bold][DRY RUN][/yellow bold] {message} "
            "Re-run with [cyan]--apply[/cyan] to commit."
        )


@contextmanager
def _open_report(path):
    """Create report parents and turn write failures into a CLI error."""
    from ._errors import humanize_oserror

    path = Path(path)
    if path.is_dir():
        raise click.ClickException(f"Report path is a directory: {path}. Choose a file name.")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as stream:
            yield stream
    except OSError as exc:
        raise click.ClickException(humanize_oserror(exc, action=f"write report to {path}")) from exc


def _write_dict_csv(path, fields, rows, *, extrasaction="raise"):
    with _open_report(path) as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction=extrasaction)
        writer.writeheader()
        writer.writerows(rows)


def _transfer_plan_table(items, title, src_label="From", dest_label="To") -> Table:
    """Component / source / destination / size table for backup, restore and migrate plans."""
    from .backup import format_bytes

    tbl = Table(title=title, box=box.SIMPLE)
    tbl.add_column("Component", style="cyan")
    tbl.add_column(src_label, style="yellow")
    tbl.add_column("→")
    tbl.add_column(dest_label, style="green")
    tbl.add_column("Size", justify="right")
    for item in items:
        tbl.add_row(item.component, item.src, "→", item.dest, format_bytes(item.size_bytes))
    return tbl


def _status(value: bool) -> str:
    return "[green]✓[/green]" if value else "[red]✗[/red]"


def _auto_export_audit(
    config: Config,
    systems: list[str],
    download_log: Optional[dict] = None,
    before_log: Optional[dict] = None,
    game_filter: Optional[str] = None,
    explicit_path: Optional[Path] = None,
    auto: bool = True,
    borrow_log: Optional[dict] = None,
    results: Optional[list] = None,
) -> None:
    """Write an audit CSV to an explicit path and/or the auto_audit_export_dir.

    ``borrow_log`` (``(system, game_name) → platform``) adds a ``wheel_borrowed_from``
    column: the LaunchBox platform whose version of the game lent its logo.

    ``download_log`` is an optional mapping of
    ``(system, game_name) → {media_type → status_str}`` produced by fetch-media runs.
    When provided, the CSV gains ``{type}_result`` columns showing what
    happened to each slot in this run (downloaded / existing / no_url / failed).

    ``before_log`` is the same shape, captured before any downloads ran,
    and adds ``{type}_before`` columns so the CSV shows both sides of the
    change instead of just the post-run snapshot.

    ``game_filter``, when given (i.e. the caller ran with ``--game``),
    limits the audit to that one game instead of every game in
    ``systems`` — running `fetch-meta`/`fetch-media --game X` shouldn't
    produce a CSV listing every other untouched game on the console.

    ``explicit_path``, when given, writes a second CSV to that exact path
    (in addition to any auto-export). Used by ``fetch-media --report``.

    ``auto=False`` skips the auto_audit_export_dir copy (a dry run, which
    writes nothing else); ``explicit_path`` is still written.

    ``results`` are the audits of ``systems`` when the caller has just made them;
    without it they are audited here.
    """
    paths_to_write: list[Path] = []
    if explicit_path is not None:
        paths_to_write.append(explicit_path)
    if auto and config.auto_audit_export_dir:
        export_dir = Path(config.auto_audit_export_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        paths_to_write.append(export_dir / f"audit_{stamp}.csv")
    if not paths_to_write:
        return
    from .audit import RomPathIndex, audit_system

    rom_index = RomPathIndex(config)
    if results is None:
        results = [audit_system(s, config, check_media_flag=True, rom_index=rom_index) for s in systems]
    if game_filter:
        for result in results:
            result.entries = [
                e for e in result.entries if e.rom_name == game_filter
            ]
    for report_path in paths_to_write:
        _write_audit_csv(
            results, report_path, download_log=download_log, before_log=before_log,
            borrow_log=borrow_log,
        )
        console.print(f"\n[dim]Audit report:[/dim] {report_path}")


def _one_system(ctx, param, value):
    """``--system`` here takes one wheel. Click keeps only the last of several,
    which would quietly skip the others (``generate-media`` takes several), so a
    second one is refused instead."""
    if len(value) > 1:
        has_all = any(isinstance(p, click.Option) and "--all" in p.opts
                      and p.name == "all_systems" for p in ctx.command.params)
        advice = "Run the command once per wheel" + (", or use --all." if has_all else ".")
        raise click.BadParameter(
            f"takes one wheel, but was given {len(value)} ({', '.join(value)}). "
            + advice,
            ctx=ctx, param=param,
        )
    return value[0] if value else None


def _single_system_option(*param_decls, **kwargs):
    """A scalar system option that rejects repeats, preserving its scalar default."""
    default = kwargs.get("default")
    if default is not None:
        kwargs["default"] = (default,)
    return click.option(*param_decls, multiple=True, callback=_one_system, **kwargs)


def _system_options(func):
    """The shared ``--system/-s`` + ``--all`` pair, in that order."""
    func = click.option("--all", "all_systems", is_flag=True)(func)
    return _single_system_option("--system", "-s", default=None)(func)


_LB_APPLY_HELP = "Commit writes (default: dry-run preview)."
_LB_BACKUP_HELP = "Skip the automatic .bak backup before writing."


def _apply_backup_options(apply_help, backup_help):
    """``--apply`` then ``--no-backup``, with the given help texts."""
    def decorate(func):
        func = click.option("--no-backup", is_flag=True, help=backup_help)(func)
        return click.option("--apply", "apply_changes", is_flag=True, help=apply_help)(func)
    return decorate


def _game_move_options(func):
    """``--apply``, ``--verbose/-v`` and ``--output-dir`` for the game reorder commands."""
    func = click.option("--output-dir", type=click.Path(), default=None,
                        help="Write the edited DB into <output-dir>/Databases/<system>/ "
                             "instead of the live HyperSpin tree.")(func)
    func = click.option("--verbose", "-v", is_flag=True,
                        help="Show full game metadata and file path.")(func)
    return click.option("--apply", "apply_changes", is_flag=True,
                        help="Commit the reorder. Without this flag, dry-run only.")(func)


# ─── root command ─────────────────────────────────────────────────────────────

class _SpinDoctorGroup(click.Group):
    """Turns a wheel database or settings file that can't be read into an error message, not a traceback."""

    def invoke(self, ctx):
        from .database import DatabaseParseError

        try:
            return super().invoke(ctx)
        except ConfigUnreadableError as exc:
            raise click.ClickException(str(exc)) from exc
        except DatabaseParseError as exc:
            raise click.ClickException(
                f"{exc}\nThis wheel's database can't be read. Restore it from a backup or fix it in HyperHQ."
            ) from exc


@click.group(cls=_SpinDoctorGroup)
@click.version_option(__version__, prog_name=__app_name__)
def cli():
    """SpinDoctor — Hyperspin arcade library manager.

    Audit ROMs, sync databases, fetch metadata & media, and generate
    RocketLauncher / RocketUI config files for your arcade cabinet.
    """


_PART_FAILED = "spindoctor.part_failed"


def _check_undo_record(path: Path, key: str, *fields: str) -> None:
    """Stop, saying why, when the undo record at *path* is gone or damaged."""
    from ._undo import read_record

    try:
        read_record(path, key, fields)
    except FileNotFoundError:
        err_console.print(f"[red]No such undo record:[/red] {escape(str(path))}\n"
                          "Once a run is undone, its record is deleted.")
        sys.exit(1)
    except ValueError as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)


def _record_to_undo(name: str, folder: Path) -> Path:
    """The record ``--undo --manifest`` names: a path, or only the file name
    (as ``--list-manifests`` shows it) of one in *folder*."""
    path = Path(name).expanduser()
    return folder / path if path.name == str(path) and not path.exists() else path


_NAMED_RECORD_HELP = "With --undo: reverse this run, not the most recent one. A path, or the record's file name."


def _mark_failed() -> None:
    """Part of a change didn't work: carry on, then exit with 1.

    The GUI, batch files and scheduled tasks only see the exit code. A command
    that only reports lists what it couldn't read and still exits with 0.
    """
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.meta[_PART_FAILED] = True


@cli.result_callback()
@click.pass_context
def _exit_code(ctx, _result, **_options):
    if ctx.meta.get(_PART_FAILED):
        sys.exit(1)   # not ctx.exit, which a command run by another command would only return


# ─── config ───────────────────────────────────────────────────────────────────

@cli.group("config")
def config_group():
    """Show or update SpinDoctor configuration.

    Run `spindoctor config init` for a first-run wizard that walks through
    every path-based setting in one go.
    """


def _shown_setting(key: str, value):
    """*value* as it may be printed: a password or key of the person's own is hidden."""
    return "***" if key in SECRET_SETTINGS and value != getattr(Config, key) and value else value


@config_group.command("show")
@click.option("--json", "as_json", is_flag=True,
              help="Print what `config set` can change as JSON: each setting's value, default, and what it does.")
def config_show(as_json):
    """Display current configuration.

    Passwords and keys are never printed, only whether you have set one.
    """
    config = _cfg()
    if config.load_error:
        _check_config(config)
    if as_json:
        from .setting_info import report
        click.echo(json.dumps(report(config), indent=2))
        return
    tbl = Table(title="SpinDoctor Configuration", box=box.ROUNDED)
    tbl.add_column("Key", style="cyan")
    tbl.add_column("Value")

    for key, val in config.to_dict().items():
        if key == "ignore_lists":
            n = sum(len(v) for v in val.values())
            tbl.add_row(key, f"[dim]{n} entries across {len(val)} system(s)[/dim]")
            continue
        display = _shown_setting(key, str(val)) or "[dim]<not set>[/dim]"
        tbl.add_row(key, display)
    console.print(tbl)


def _parse_list_setting(value: str) -> list[str]:
    """``config set`` value for a list setting.

    Accepts a JSON array (``["USA", "Japan"]``) or a comma-separated list
    (``USA, Japan``); an empty value clears the list.  Raises ``ValueError``
    for anything else, so a list is never saved as a plain string.
    """
    text = value.strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(str(e)) from e
        if not isinstance(parsed, list) or not all(isinstance(v, str) for v in parsed):
            raise ValueError("expected a JSON array of strings")
        return [v.strip() for v in parsed if v.strip()]
    return [v.strip() for v in text.split(",") if v.strip()]


_ON_OFF = {"true": True, "yes": True, "on": True, "1": True,
           "false": False, "no": False, "off": False, "0": False}


def _parse_on_off(value: str) -> bool:
    """``config set`` value for a yes/no setting, in any capitals. A word that
    isn't known raises ``ValueError``: taking it for "off" would turn off backups."""
    try:
        return _ON_OFF[value.strip().casefold()]
    except KeyError:
        raise ValueError(f"not a yes or a no: {value!r}") from None


@config_group.command("set", help=f"""Set a configuration value.

Type a folder or file as a full path. Quotes around it are left out.
For a true or false setting, on, off, yes, no, 1, and 0 work too.

\b
Keys:
{key_help()}

The GUI keeps its window and form settings (gui_*) itself.
""")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str):
    config = _cfg()
    if key not in config.to_dict() or key in ("ignore_lists", "ledblinky_default_colors"):
        err_console.print(f"[red]Unknown config key:[/red] {key}")
        sys.exit(1)
    current = getattr(config, key)
    if key == "default_metadata_source":
        from .scraper import SINGLE_SOURCES, SOURCE_ALIASES, parse_source_list
        value = value.strip().lower()
        try:
            parts = parse_source_list(value)
        except ValueError:
            parts = []
        if not parts or (len(parts) == 1 and parts[0] not in SOURCE_ALIASES + SINGLE_SOURCES):
            err_console.print(
                f"[red]Invalid value for[/red] {key}: {value!r} "
                f"(expected one of: {', '.join(BY_KEY[key].choices)}, "
                f"or a comma list such as launchbox,thegamesdb)"
            )
            sys.exit(1)
        value = ",".join(parts)
    if kind_of(key) == "choice":
        value = value.strip().lower()
        if value not in BY_KEY[key].choices:
            err_console.print(
                f"[red]Invalid value for[/red] {key}: {value!r} (expected one of: {', '.join(BY_KEY[key].choices)})"
            )
            sys.exit(1)
    if key in PATH_SETTINGS:
        try:
            value = Config.clean_value(key, value)
        except ValueError as exc:
            err_console.print(f"[red]Not saved:[/red] {escape(str(exc))}")
            sys.exit(1)
    if isinstance(current, dict):
        # Mappings (system_overrides, game_overrides, …) have their own
        # commands; a plain string here would replace the whole mapping.
        err_console.print(
            f"[red]{key} is a mapping and can't be set with config set.[/red] "
            "Edit it with its own command (e.g. config system, config game-override) or in config.json."
        )
        sys.exit(1)
    try:
        if isinstance(current, list):
            new_val = _parse_list_setting(value)
        elif isinstance(current, bool):
            new_val: object = _parse_on_off(value)
        elif isinstance(current, int):
            new_val = int(value)
        elif isinstance(current, float):
            new_val = float(value)
        else:
            new_val = value
    except ValueError:
        expected = (
            'a comma-separated list, e.g. "USA, Japan", or a JSON array'
            if isinstance(current, list) else
            "true or false; on, off, yes, no, 1, and 0 work too" if isinstance(current, bool) else
            "a whole number" if isinstance(current, int) else "a number"
        )
        err_console.print(f"[red]Not saved.[/red] Invalid value for {key}: {escape(repr(value))} (expected {expected})")
        sys.exit(1)
    lo, hi = (BY_KEY[key].low, BY_KEY[key].high) if key in BY_KEY else (None, None)
    if lo is not None:
        if not (lo <= float(new_val) <= hi):
            err_console.print(
                f"[red]Out of range for[/red] {key}: {new_val} "
                f"(must be between {lo} and {hi})"
            )
            sys.exit(1)
    setattr(config, key, new_val)
    save_config(config)
    console.print(f"[green]✓[/green] Set [cyan]{key}[/cyan] = {_shown_setting(key, new_val)!r}")
    problem = config.path_problem(key) if key in PATH_SETTINGS else ""
    if problem:
        console.print(f"[yellow]Check it: {key} {escape(problem)}[/yellow]")


# Wizard fields: (key, prompt label, hardcoded Windows default, allow_blank).
# allow_blank=True keys accept "-" as a sentinel to clear the value.
# (key, prompt, allow_blank). No default paths: a key that isn't set yet
# must be typed (required) or defaults to "-" (optional, left blank), so the
# wizard never saves a path the user didn't choose.
_INIT_FIELDS: tuple[tuple[str, str, bool], ...] = (
    ("roms_dir",              "ROMs directory (one sub-folder per system)",        False),
    ("hyperspin_dir",         "HyperSpin directory (has Databases/ and Media/)",   False),
    ("emulators_dir",         "Emulators directory",                               False),
    ("rocketlauncher_dir",    "RocketLauncher directory",                          False),
    ("ledblinky_dir",         "LEDBlinky install directory ('-' to skip)",         True),
    ("mame_executable",       "MAME executable ('-' to skip)",                     True),
    ("output_dir",            "Staging directory for generated files (unused by most commands — prefer --output-dir flag) ('-' to skip)", True),
    ("auto_audit_export_dir", "Auto-audit export directory ('-' to skip)",         True),
)


@config_group.command("init")
def config_init():
    """First-run setup wizard — prompt for every path-based config key in order.

    Required paths have no default the first time; type them. For optional
    keys, press Enter (or type '-') to leave the value blank. Existing values
    (from a previous run) are offered as the defaults, so re-running the
    wizard refines rather than overwrites.
    """
    config = _cfg()
    if config.load_error:
        _check_config(config)
    console.print(Panel.fit(
        "[bold]SpinDoctor first-run setup[/bold]\n"
        "Press [cyan]Enter[/cyan] to keep a value already set. "
        "Type [cyan]-[/cyan] to leave an optional path blank.",
        box=box.ROUNDED,
    ))

    pending: dict[str, str] = {}
    for key, label, allow_blank in _INIT_FIELDS:
        existing = getattr(config, key, "") or ""
        default = existing or ("-" if allow_blank else None)
        while key not in pending:
            answer = click.prompt(label, default=default, show_default=True).strip()
            if allow_blank and answer == "-":
                pending[key] = ""
                continue
            try:
                value = Config.clean_value(key, answer)
            except ValueError as exc:
                if answer != existing:
                    err_console.print(f"[red]{escape(str(exc))}[/red]")
                    continue
                value = existing
            if value or allow_blank:
                pending[key] = value

    tbl = Table(title="Review", box=box.ROUNDED)
    tbl.add_column("Key", style="cyan")
    tbl.add_column("Value")
    for key, val in pending.items():
        tbl.add_row(key, val or "[dim]<not set>[/dim]")
    console.print(tbl)

    if not click.confirm("Save this configuration?", default=True):
        console.print("[yellow]Canceled — no changes written.[/yellow]")
        return

    for key, val in pending.items():
        setattr(config, key, val)
    save_config(config)

    problems = config.path_problems()
    if not problems:
        console.print("[green]✓ Setup complete.[/green] Run [cyan]spindoctor doctor[/cyan] for a full health check.")
    else:
        console.print("[green]✓ Saved.[/green] [yellow]But check these:[/yellow]")
        for key, problem in problems.items():
            err_console.print(f"  [yellow]•[/yellow] {key} {escape(problem)}")
        console.print("Correct them with [cyan]spindoctor config init[/cyan], or connect the drive they are on.")


# ─── config: verify scraper credentials ───────────────────────────────────────


@config_group.command("verify-credentials")
@click.option("--ss-user", default=None,
              help="ScreenScraper username override (defaults to "
                   "``screenscraper_user`` in config.json).")
@click.option("--ss-pass", default=None,
              help="ScreenScraper password override (defaults to "
                   "``screenscraper_pass`` in config.json).")
@click.option("--ss-devid", default=None,
              help="ScreenScraper developer-account id override "
                   "(defaults to ``screenscraper_devid`` in config.json).")
@click.option("--ss-devpassword", default=None,
              help="ScreenScraper developer-account password override "
                   "(defaults to ``screenscraper_devpassword`` in config.json).")
@click.option("--tgdb-key", default=None,
              help="TheGamesDB API key override (defaults to "
                   "``thegamesdb_key`` in config.json).")
@click.option("--json", "as_json", is_flag=True,
              help="Emit JSON for the GUI's Test accounts button to "
                   "consume.")
def config_verify_credentials(ss_user, ss_pass, ss_devid, ss_devpassword, tgdb_key, as_json):
    """Probe ScreenScraper and TheGamesDB to check the configured credentials.

    Each provider is contacted once. Values from ``--ss-user`` /
    ``--ss-pass`` / ``--tgdb-key`` override the saved config (so a GUI
    user can test unsaved Setup-form values before clicking Save).
    Missing flags fall back to the saved config; missing-everywhere
    probes are skipped, not failed.

    \b
    Examples:
      # Test what's currently saved in config.json
      spindoctor config verify-credentials

      # Test a candidate ScreenScraper login without saving it first
      spindoctor config verify-credentials --ss-user alice --ss-pass secret

      # JSON output — the GUI's Test accounts button uses this
      spindoctor config verify-credentials --json
    """
    from . import scraper as scraper_mod

    cfg = _cfg()
    ss_user_eff = ss_user if ss_user is not None else (cfg.screenscraper_user or "")
    ss_pass_eff = ss_pass if ss_pass is not None else (cfg.screenscraper_pass or "")
    ss_devid_eff = ss_devid if ss_devid is not None else (cfg.screenscraper_devid or "")
    ss_devpw_eff = (ss_devpassword if ss_devpassword is not None
                    else (cfg.screenscraper_devpassword or ""))
    tgdb_key_eff = tgdb_key if tgdb_key is not None else (cfg.thegamesdb_key or "")

    results: dict[str, dict] = {}
    if ss_user_eff or ss_pass_eff:
        ok, msg = scraper_mod.verify_screenscraper(
            ss_user_eff, ss_pass_eff,
            # Blank means the bundled value, as for a download, and not the saved one.
            devid=ss_devid_eff or Config.screenscraper_devid,
            devpassword=ss_devpw_eff or Config.screenscraper_devpassword,
        )
        results["screenscraper"] = {
            "ok": ok, "status": "ok" if ok else "fail", "message": msg,
        }
    else:
        results["screenscraper"] = {
            "ok": None, "status": "skipped",
            "message": "no credentials provided",
        }
    if tgdb_key_eff:
        ok, msg = scraper_mod.verify_thegamesdb(tgdb_key_eff)
        results["thegamesdb"] = {
            "ok": ok, "status": "ok" if ok else "fail", "message": msg,
        }
    else:
        results["thegamesdb"] = {
            "ok": None, "status": "skipped",
            "message": "no API key provided",
        }

    any_failed = any(r["status"] == "fail" for r in results.values())
    labels = {"screenscraper": "ScreenScraper", "thegamesdb": "TheGamesDB"}
    if as_json:
        click.echo(json.dumps(results, indent=2))
    else:
        for provider, r in results.items():
            label = labels.get(provider, provider)
            if r["status"] == "ok":
                console.print(f"[green]✓[/green] {label}: {r['message']}")
            elif r["status"] == "fail":
                console.print(f"[red]✗[/red] {label}: {r['message']}")
            else:
                console.print(f"[dim]— {label}: {r['message']}[/dim]")
        if all(r["status"] == "skipped" for r in results.values()):
            console.print("[yellow]No account is filled in, so nothing was tested.[/yellow]")
    if any_failed:
        sys.exit(1)


# ─── config system overrides ──────────────────────────────────────────────────

# Layout values supported by spindoctor/organize.py.  "flat" disables the
# default folder restructuring rule for a system.
_LAYOUT_CHOICES = ("per-game-folder", "multi-disc-m3u", "flat")


class _BlankOr(click.ParamType):
    """*inner*'s values, or "" for an option whose blank value removes the setting."""

    def __init__(self, inner: click.ParamType):
        self.inner = inner
        self.name = inner.name

    def convert(self, value, param, ctx):
        if isinstance(value, str) and not value.strip():
            return ""
        return self.inner.convert(value, param, ctx)


@config_group.group("system")
def config_system_group():
    """Per-system overrides for ROM extensions, scraper IDs, layout, emulator.

    Lets you add support for consoles SpinDoctor doesn't yet know about
    without editing source code.
    """


@config_system_group.command("set")
@click.argument("system_name")
@click.option("--screenscraper-id", type=_BlankOr(click.INT), default=None,
              help="ScreenScraper platform ID (integer).")
@click.option("--thegamesdb-id", type=_BlankOr(click.INT), default=None,
              help="TheGamesDB platform ID (integer).")
@click.option("--rom-extensions", default=None,
              help="ROM file types, such as zip,7z,iso. \".zip\", \"*.zip\", and \"zip; 7z\" work too.")
@click.option("--layout", default=None, type=_BlankOr(click.Choice(_LAYOUT_CHOICES)),
              metavar=f"[{'|'.join(_LAYOUT_CHOICES)}]",
              help="ROM folder layout. 'flat' disables a built-in rule.")
@click.option("--emulator", default=None,
              help="RocketLauncher emulator name (e.g. RetroArch, MAME, Daphne).")
@click.option("--rom-path", default=None,
              help="Exact ROM folder path for this system. Used by generate-config "
                   "as Rom_Path= instead of roms_dir/<SystemName>. Useful when ROMs "
                   "share a folder (e.g. MAME variants) or live under a non-standard name.")
@click.option("--launchbox-platform", "launchbox_platforms", multiple=True,
              help="LaunchBox platform name(s) to search for this wheel, in order "
                   "(e.g. \"Sony PSP Minis\"). Repeatable. Default: the wheel's own "
                   "name, then SpinDoctor's known aliases.")
@click.option("--libretro-system", "libretro_systems", multiple=True,
              help="libretro-thumbnails repository for this wheel, in order "
                   "(e.g. \"Nintendo - Nintendo DS\"). Repeatable. Default: "
                   "SpinDoctor's table, then \"<Maker> - <Rest>\" of the wheel's name.")
def config_system_set(system_name, screenscraper_id, thegamesdb_id,
                      rom_extensions, layout, emulator, rom_path, launchbox_platforms,
                      libretro_systems):
    """Add or update overrides for SYSTEM_NAME.

    Options left out keep what is saved. A blank value ("") removes that
    override, so the built-in default applies again.

    \b
    Example — make SpinDoctor aware of a hypothetical PS7 install:
      spindoctor config system set "Sony Playstation 7" \\
          --screenscraper-id 999 \\
          --rom-extensions ps7,iso \\
          --layout per-game-folder \\
          --emulator RPCS7

    \b
    Example — fix ROM path and emulator for a non-standard system:
      spindoctor config system set "Panasonic 3DO" \\
          --emulator RetroArch \\
          --rom-path "J:\\Games\\3DO"

    \b
    Example — go back to the built-in emulator:
      spindoctor config system set "Panasonic 3DO" --emulator ""
    """
    config = _cfg()
    overrides = dict(config.system_overrides)
    entry = dict(overrides.get(system_name, {}))
    if rom_extensions and rom_extensions.strip():
        types = rom_extensions_of(rom_extensions)
        wrong = [t for t in types if any(ch in _WIN_FILENAME_FORBIDDEN for ch in t)] or (not types and [rom_extensions])
        if wrong:
            err_console.print(f"[red]Not a file type:[/red] {escape(', '.join(wrong))}. "
                              "Write them like zip,7z,iso. Nothing was saved.")
            sys.exit(1)

    given = {
        "screenscraper_id": screenscraper_id,
        "thegamesdb_id": thegamesdb_id,
        "rom_extensions": None if rom_extensions is None else rom_extensions_of(rom_extensions),
        "layout": layout,
        "emulator": None if emulator is None else emulator.strip(),
        "rom_path": None if rom_path is None else rom_path.strip(),
    }
    for key, values in (("launchbox_platform", launchbox_platforms), ("libretro_system", libretro_systems)):
        if values:
            names = [p.strip() for p in values if p.strip()]
            given[key] = names[0] if len(names) == 1 else names
    given = {key: value for key, value in given.items() if value is not None}
    removed = {key: entry.pop(key) for key, value in given.items() if value in ("", []) and key in entry}
    entry.update((key, value) for key, value in given.items() if value not in ("", []))

    if not given and not entry:
        err_console.print(
            "[red]Nothing to set.[/red] Pass at least one of "
            "--screenscraper-id / --thegamesdb-id / --rom-extensions / --layout / "
            "--emulator / --rom-path / --launchbox-platform / --libretro-system."
        )
        sys.exit(1)

    if not entry and not removed:
        console.print(f"[yellow]No overrides set for {system_name}.[/yellow]")
        return
    overrides[system_name] = entry
    if not entry:
        del overrides[system_name]
    config.system_overrides = overrides
    save_config(config)
    if entry:
        console.print(f"[green]✓[/green] Override saved for [cyan]{system_name}[/cyan]:")
        for k, v in entry.items():
            console.print(f"    [dim]{k}:[/dim] {v}")
    for k, v in removed.items():
        console.print(f"[green]✓[/green] Removed the {k} override for [cyan]{system_name}[/cyan] (it was {v}).")


@config_system_group.command("clear")
@click.argument("system_name")
def config_system_clear(system_name):
    """Remove all overrides for SYSTEM_NAME (falls back to built-in defaults)."""
    config = _cfg()
    if system_name not in config.system_overrides:
        console.print(f"[yellow]No overrides set for {system_name}.[/yellow]")
        return
    config.system_overrides = {
        k: v for k, v in config.system_overrides.items() if k != system_name
    }
    save_config(config)
    console.print(f"[green]✓[/green] Cleared overrides for [cyan]{system_name}[/cyan].")


@config_system_group.command("list")
def config_system_list():
    """Show all per-system overrides."""
    config = _cfg()
    if not config.system_overrides:
        console.print("[dim]No system overrides configured.[/dim]")
        return
    tbl = Table(title="System Overrides", box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("Override")
    tbl.add_column("Value")
    for sys_name in sorted(config.system_overrides):
        entry = config.system_overrides[sys_name]
        for k, v in entry.items():
            tbl.add_row(sys_name, k, str(v))
    console.print(tbl)


@config_group.group("game-override")
def config_game_override_group():
    """Per-(system, game) overrides forcing a specific scraper game ID.

    Use this when a title doesn't match well by name (language barrier,
    alternate punctuation, a remaster's subtitle, etc.) — find the right
    game on the scraper's own site, copy its ID from the URL, and set it
    here once. fetch-meta/fetch-media use the override automatically for
    that exact (system, game) from then on, bypassing name matching
    entirely — no need to pass anything extra at fetch time.
    """


def _save_game_ids(config: Config, system_name: str, game_name: str, ids: dict) -> None:
    """Save the IDs of one game, or with none left take it off the list."""
    overrides = dict(config.game_overrides)
    games = {name: saved for name, saved in overrides.get(system_name, {}).items() if name != game_name}
    if ids:
        games[game_name] = ids
    overrides[system_name] = games
    if not games:
        del overrides[system_name]
    config.game_overrides = overrides
    save_config(config)


@config_game_override_group.command("set")
@click.argument("system_name")
@click.argument("game_name")
@click.option("--screenscraper-id", "screenscraper_id_raw", default=None,
              help="ScreenScraper game ID or full URL — e.g. screenscraper.fr/gameinfos.php?gameid=5775.")
@click.option("--thegamesdb-id", "thegamesdb_id_raw", default=None,
              help="TheGamesDB game ID or full URL — e.g. thegamesdb.net/game/11251/.")
@click.option("--steam-app-id", "steam_app_id_raw", default=None,
              help="Steam App ID or store URL — e.g. store.steampowered.com/app/1145360/Hades/. "
                   "Stored for reference; use fetch-steam-media to download Steam media.")
def config_game_override_set(system_name, game_name,
                             screenscraper_id_raw, thegamesdb_id_raw, steam_app_id_raw):
    """Force specific scraper IDs or a Steam App ID for SYSTEM_NAME / GAME_NAME.

    All ID options accept either a bare integer/numeric string or a full URL
    copied from the scraper or Steam store page — the ID is extracted
    automatically. An empty value ("") removes that ID and keeps the others.

    \b
    Example — a title that doesn't match well by name:
      spindoctor config game-override set "Nintendo DS" "Golden Sun - Dark Dawn (USA)" \\
          --screenscraper-id 5775 \\
          --thegamesdb-id 11251
    Example — store the Steam App ID for later media fetching:
      spindoctor config game-override set "PC Games" "Hades" \\
          --steam-app-id "https://store.steampowered.com/app/1145360/Hades/"
    """
    if screenscraper_id_raw is None and thegamesdb_id_raw is None and steam_app_id_raw is None:
        err_console.print(
            "[red]Nothing to set.[/red] Pass at least one of "
            "--screenscraper-id / --thegamesdb-id / --steam-app-id."
        )
        sys.exit(1)

    from .scraper import extract_screenscraper_id, extract_steam_app_id, extract_thegamesdb_id

    screenscraper_id: Optional[int] = None
    if screenscraper_id_raw:
        screenscraper_id = extract_screenscraper_id(screenscraper_id_raw)
        if screenscraper_id is None:
            err_console.print(
                f"[red]Cannot parse ScreenScraper ID from:[/red] {screenscraper_id_raw!r}\n"
                "Expected a bare integer or a URL containing gameid=<N>."
            )
            sys.exit(1)

    thegamesdb_id: Optional[int] = None
    if thegamesdb_id_raw:
        thegamesdb_id = extract_thegamesdb_id(thegamesdb_id_raw)
        if thegamesdb_id is None:
            err_console.print(
                f"[red]Cannot parse TheGamesDB ID from:[/red] {thegamesdb_id_raw!r}\n"
                "Expected a bare integer or a URL containing id=<N> or /game/<N>/."
            )
            sys.exit(1)

    steam_app_id: Optional[str] = None
    if steam_app_id_raw:
        steam_app_id = extract_steam_app_id(steam_app_id_raw)
        if steam_app_id is None:
            err_console.print(
                f"[red]Cannot parse Steam App ID from:[/red] {steam_app_id_raw!r}\n"
                "Expected a bare numeric ID or a store.steampowered.com/app/<ID>/ URL."
            )
            sys.exit(1)

    config = _cfg()
    entry = dict(config.game_overrides.get(system_name, {}).get(game_name, {}))
    if screenscraper_id is not None:
        entry["screenscraper_id"] = screenscraper_id
    if thegamesdb_id is not None:
        entry["thegamesdb_id"] = thegamesdb_id
    if steam_app_id is not None:
        entry["steam_app_id"] = steam_app_id
    for key, raw in (("screenscraper_id", screenscraper_id_raw), ("thegamesdb_id", thegamesdb_id_raw),
                     ("steam_app_id", steam_app_id_raw)):
        if raw == "":
            entry.pop(key, None)
    _save_game_ids(config, system_name, game_name, entry)
    if not entry:
        console.print(f"[green]✓[/green] {escape(game_name)} on {escape(system_name)} has no saved ID any more.")
        return
    console.print(
        f"[green]✓[/green] Override saved for [cyan]{system_name}[/cyan] / "
        f"[cyan]{game_name}[/cyan]:"
    )
    for k, v in entry.items():
        console.print(f"    [dim]{k}:[/dim] {v}")


@config_game_override_group.command("clear")
@click.argument("system_name")
@click.argument("game_name")
def config_game_override_clear(system_name, game_name):
    """Remove the override for SYSTEM_NAME / GAME_NAME (falls back to normal matching)."""
    config = _cfg()
    if game_name not in config.game_overrides.get(system_name, {}):
        console.print(
            f"[yellow]No override set for '{game_name}' on {system_name}.[/yellow]"
        )
        return
    _save_game_ids(config, system_name, game_name, {})
    console.print(
        f"[green]✓[/green] Cleared override for [cyan]{system_name}[/cyan] / "
        f"[cyan]{game_name}[/cyan]."
    )


@config_game_override_group.command("list")
@_single_system_option("--system", default=None, help="Limit to one system.")
@click.option("--json", "as_json", is_flag=True, help="Print them as JSON: system, then game, then its IDs.")
def config_game_override_list(system, as_json):
    """Show all per-game scraper-ID overrides."""
    config = _cfg()
    overrides = config.game_overrides
    if system:
        overrides = {system: overrides[system]} if system in overrides else {}
    if as_json:
        click.echo(json.dumps(overrides))
        return
    if not overrides:
        console.print("[dim]No game overrides configured.[/dim]")
        return
    tbl = Table(title="Game Overrides", box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("Game", style="cyan")
    tbl.add_column("Override")
    tbl.add_column("Value")
    for sys_name in sorted(overrides):
        for game_name in sorted(overrides[sys_name]):
            entry = overrides[sys_name][game_name]
            for k, v in entry.items():
                tbl.add_row(sys_name, game_name, k, str(v))
    console.print(tbl)


# ─── emulator-title ───────────────────────────────────────────────────────────

@cli.group("emulator-title")
def emulator_title_group():
    """Manage emulator window-title mappings for synthetic wheel launches.

    \b
    SpinDoctor writes FadeTitle= into PCLauncher INI entries so that
    PCLauncher can detect the game window by title rather than by PID.
    This avoids the "error waiting for window ahk_pid XXXX" error that
    occurs with DirectX emulators running in exclusive fullscreen.

    \b
    Built-in mappings (MAME, RetroArch, ZiNc, Demul, PCSX2, Dolphin,
    Project64) work automatically.  Use this group to add any emulator
    not in the built-in list, or to override a built-in entry.

    \b
    The emulator name must match exactly what RocketLauncherUI shows as
    the emulator name (the Default_Emulator= value in
    Settings/<System>/Emulators.ini).  The title value is matched as a
    case-insensitive substring of the emulator's window title.
    """


@emulator_title_group.command("set")
@click.argument("emulator_name")
@click.argument("window_title")
def emulator_title_set(emulator_name, window_title):
    """Map EMULATOR_NAME to WINDOW_TITLE for FadeTitle detection.

    \b
    Example:
      spindoctor emulator-title set "Supermodel" "Supermodel"
      spindoctor emulator-title set "Model 2" "Sega Model 2"
      spindoctor emulator-title set "Teknoparrot" "TeknoParrot"

    \b
    After setting, run a wheel rebuild (--apply) to update the INI files.
    """
    from .config import save_config
    config = _cfg()
    config.emulator_window_titles[emulator_name] = window_title
    save_config(config)
    console.print(
        f"[green]✓[/green] [cyan]{emulator_name}[/cyan] → [bold]{window_title}[/bold]"
    )


@emulator_title_group.command("remove")
@click.argument("emulator_name")
def emulator_title_remove(emulator_name):
    """Remove a custom window-title mapping (falls back to built-in default)."""
    from .config import save_config
    config = _cfg()
    if emulator_name not in config.emulator_window_titles:
        console.print(f"[yellow]No custom mapping for '{emulator_name}' — nothing to remove.[/yellow]")
        return
    del config.emulator_window_titles[emulator_name]
    save_config(config)
    console.print(f"[green]✓[/green] Removed custom mapping for [cyan]{emulator_name}[/cyan].")


@emulator_title_group.command("list")
def emulator_title_list():
    """List all emulator window-title mappings (built-in + custom overrides)."""
    from .rocketlauncher import EMULATOR_WINDOW_TITLES
    config = _cfg()
    merged = {**EMULATOR_WINDOW_TITLES, **config.emulator_window_titles}

    tbl = Table(title="Emulator Window Titles", box=box.ROUNDED)
    tbl.add_column("Emulator", style="cyan")
    tbl.add_column("FadeTitle value")
    tbl.add_column("Source")

    for name in sorted(merged):
        if name in config.emulator_window_titles:
            src = "[bold yellow]custom[/bold yellow]"
            if name in EMULATOR_WINDOW_TITLES and config.emulator_window_titles[name] != EMULATOR_WINDOW_TITLES[name]:
                src = "[bold yellow]custom (overrides built-in)[/bold yellow]"
        else:
            src = "[dim]built-in[/dim]"
        tbl.add_row(name, merged[name], src)

    console.print(tbl)
    if not config.emulator_window_titles:
        console.print("[dim]No custom mappings. Add with: spindoctor emulator-title set <name> <title>[/dim]")


# ─── commands ─────────────────────────────────────────────────────────────────

@cli.command("commands")
@click.option("--json", "as_json", is_flag=True,
              help="Print each command's arguments and options too, as JSON. Used by the GUI's Console page.")
def list_commands(as_json):
    """List every command and what it does."""
    from .command_list import describe

    entries = describe(cli)
    if as_json:
        click.echo(json.dumps(entries))
        return
    tbl = Table(box=box.SIMPLE)
    tbl.add_column("Command", style="cyan", no_wrap=True)
    tbl.add_column("What it does", overflow="fold")
    for entry in entries:
        tbl.add_row(escape(entry["command"]), escape(entry["does"]))
    console.print(tbl)
    console.print("[dim]Add --help to a command to see what it takes.[/dim]")


# ─── systems ──────────────────────────────────────────────────────────────────

@cli.command("systems")
@click.option("--pc-only", is_flag=True, help="Only systems configured to use PCLauncher in RocketLauncher.")
@click.option("--json", "as_json", is_flag=True, help="Print system names as JSON.")
def list_systems(pc_only, as_json):
    """List all detected systems."""
    config = _checked_cfg()
    systems = get_systems(config)
    if pc_only:
        from .rocketlauncher import _read_system_default_emulator

        rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
        systems = [
            name for name in systems
            if rl_dir and _read_system_default_emulator(name, rl_dir).lower() == "pclauncher"
        ]
    if as_json:
        click.echo(json.dumps(systems))
        return
    if not systems:
        console.print("[yellow]No systems found.[/yellow]")
        return
    tbl = Table(title="Detected Systems", box=box.ROUNDED)
    tbl.add_column("#", style="dim")
    tbl.add_column("System", style="cyan")
    tbl.add_column("ROMs", justify="center")
    tbl.add_column("Database", justify="center")
    tbl.add_column("Ignored", justify="right", style="dim")
    for i, sys_name in enumerate(systems, 1):
        has_roms = (Path(config.roms_dir) / sys_name).exists()
        db_dir = config.databases_dir / sys_name
        has_db = bool(list(db_dir.glob("*.xml"))) if db_dir.exists() else False
        ignored = len(config.ignore_lists.get(sys_name, []))
        tbl.add_row(str(i), sys_name, _status(has_roms), _status(has_db),
                    str(ignored) if ignored else "—")
    console.print(tbl)


# ─── audit ────────────────────────────────────────────────────────────────────

@cli.command("audit")
@_system_options
@click.option("--no-media", is_flag=True, help="Skip media checks (faster).")
@click.option("--no-fuzzy", is_flag=True, help="Skip fuzzy ROM/DB matching.")
@click.option("--detailed", is_flag=True,
              help="Show per-file details (size, dimensions, video length) "
                   "for every game that needs attention, and list the games "
                   "hidden by a commented-out entry.")
@click.option("--report", "-r", type=click.Path(dir_okay=False), default=None,
              help="Write CSV report to this path.")
@click.option("--show-matched", is_flag=True,
              help="Also print the count of fully-matched games "
                   "(default: only problems are shown).")
@click.option("--json", "as_json", is_flag=True,
              help="Print per system, as JSON: the number of games, the ROMs that aren't in the database, "
                   "the games without a ROM, and the ones that lack info or media.")
def audit(system, all_systems, no_media, no_fuzzy, detailed, report, show_matched, as_json):
    """Audit ROM files against the Hyperspin database and media assets.

    Reports ROMs missing from the database, orphan DB entries, incomplete
    metadata, missing media, fuzzy-matched variants, and ignored games.

    Add --detailed to append a per-file breakdown (path, size, dimensions,
    video length) for every game that needs attention.
    """
    from ._findings import audit_findings

    config = _checked_cfg()
    if as_json:
        _print_missing_json(config, system, all_systems, no_media)
        return
    systems = _resolve_systems(config, system, all_systems)

    from .audit import RomPathIndex, audit_system

    all_results: list[SystemAuditResult] = []
    rom_index = RomPathIndex(config)  # one folder listing per run, however many wheels share it
    with _make_progress(elapsed=True) as prog:
        task = prog.add_task("Auditing...", total=len(systems))
        for sys_name in systems:
            prog.update(task, description=f"Auditing [cyan]{sys_name}[/cyan]...")
            all_results.append(
                audit_system(sys_name, config,
                             check_media_flag=not no_media,
                             fuzzy=not no_fuzzy,
                             rom_index=rom_index)
            )
            prog.advance(task)

    for result in all_results:
        _print_audit_result(result, show_matched, detailed=detailed)

    if detailed:
        _print_detailed_section(all_results, config)

    if report:
        _write_audit_csv(all_results, Path(report))
        console.print(f"\n[green]Report saved:[/green] {escape(str(report))}")
    else:
        _auto_export_audit(config, systems, results=all_results)
    _print_closing_lines(*audit_findings(all_results, _wheels_skipped()))


def _print_missing_json(config: Config, system, all_systems: bool, no_media: bool) -> None:
    from .audit import RomPathIndex, audit_system, missing_rom_folders

    systems = _systems_for_json(config, system, all_systems, own_games=True)
    rom_index, out = RomPathIndex(config), []
    for name in systems:
        result = audit_system(name, config, check_media_flag=not no_media, fuzzy=False, rom_index=rom_index)
        listed = [e for e in result.entries if e.in_database and not e.ignored]
        no_rom = [e.rom_name for e in result.db_only]
        if no_rom and missing_rom_folders(name, config, no_rom, rom_index):
            no_rom = []         # the drive is away: nothing is known to be gone
        lacking = [{"game": e.rom_name, "info": e.missing_metadata,
                    "media": [] if no_media else e.media.missing()} for e in listed]
        out.append({
            "system": name, "games": len(listed), "new_roms": [e.rom_name for e in result.roms_only],
            "without_rom": no_rom, "missing": [game for game in lacking if game["info"] or game["media"]],
        })
    click.echo(json.dumps(out))


def _print_audit_result(result: SystemAuditResult, show_matched: bool,
                        detailed: bool = False) -> None:
    console.print(Panel(f" {result.system_name} ", style="bold blue"))

    grid = Table.grid(padding=(0, 2))
    grid.add_row("[cyan]Total ROMs:[/cyan]", str(result.total_roms))
    grid.add_row("[cyan]Total DB entries:[/cyan]", str(result.total_db_entries))
    grid.add_row("[green]Exact matches:[/green]", str(result.roms_in_db))
    grid.add_row("[yellow]ROMs not in DB:[/yellow]", str(result.roms_not_in_db))
    hidden = result.commented_out_roms
    if hidden:
        grid.add_row("[dim]Hidden by a commented-out entry:[/dim]", str(len(hidden)))
    # A Rom_Path folder other wheels use too (e.g. the MAME folder): only this
    # wheel's games are taken from it, so say why its other ROMs aren't listed.
    for folder, others in result.shared_rom_folders.items():
        also = ", ".join(others[:3]) + (f" +{len(others) - 3} more" if len(others) > 3 else "")
        grid.add_row(
            "[dim]Shared ROM folder:[/dim]",
            f"{escape(folder)} [dim](also used by {escape(also)}; "
            f"ROMs there that aren't in this database aren't listed)[/dim]",
        )
    grid.add_row("[blue]Fuzzy matches (ROM↔DB variants):[/blue]", str(len(result.fuzzy_matches)))
    grid.add_row("[red]DB entries with no ROM:[/red]", str(result.db_entries_no_rom))
    grid.add_row("[magenta]Incomplete metadata:[/magenta]", str(len(result.missing_metadata_entries)))
    grid.add_row("[magenta]Missing media:[/magenta]",
                 str(len(result.missing_media_entries)) if result.media_checked else "not checked")
    grid.add_row("[dim]Ignored:[/dim]", str(result.ignored_count))

    # MAME -listxml enrichment, if available
    listxml_checked = [e for e in result.entries if e.has_mame_input is not None]
    if listxml_checked:
        with_input = sum(1 for e in listxml_checked if e.has_mame_input)
        no_input = sum(1 for e in listxml_checked if e.has_mame_input is False)
        not_listed = len(result.entries) - len(listxml_checked)
        grid.add_row(
            "[cyan]MAME controls (-listxml):[/cyan]",
            f"[green]{with_input}[/green] with input · "
            f"[yellow]{no_input}[/yellow] no-input · "
            f"[red]{not_listed}[/red] not listed",
        )
    elif result.listxml_error:
        # MAME enrichment was requested but failed — surface the cause
        # so users don't read the (empty) control rows as "every ROM
        # lacks input mappings".
        grid.add_row(
            "[red]MAME controls (-listxml):[/red]",
            f"[red]unavailable —[/red] {result.listxml_error}",
        )
    console.print(grid)

    if result.fuzzy_matches:
        console.print("\n[blue bold]Fuzzy-matched ROM variants:[/blue bold]")
        tbl = Table(box=box.SIMPLE, show_header=True)
        tbl.add_column("ROM file", style="yellow")
        tbl.add_column("DB entry", style="cyan")
        tbl.add_column("Conf.", width=6)
        tbl.add_column("DB description", style="dim")
        for f in result.fuzzy_matches[:30]:
            desc = f.db_entry.description if f.db_entry else ""
            tbl.add_row(f.rom_name, f.db_name, f"{f.score:.0%}", desc)
        if len(result.fuzzy_matches) > 30:
            console.print(f"  [dim]... and {len(result.fuzzy_matches) - 30} more[/dim]")
        console.print(tbl)

    if result.roms_only:
        console.print("\n[yellow bold]ROMs not in database:[/yellow bold]")
        for e in result.roms_only[:50]:
            console.print(f"  [yellow]•[/yellow] {e.rom_name}")
        if len(result.roms_only) > 50:
            console.print(f"  [dim]... and {len(result.roms_only) - 50} more[/dim]")

    if detailed and hidden:
        console.print("\n[bold]Hidden by a commented-out entry[/bold] [dim](off the wheel on purpose; "
                      "update-db leaves them out):[/dim]")
        for e in hidden:
            console.print(f"  [dim]•[/dim] {escape(e.rom_name)}")

    if result.db_only:
        console.print("\n[red bold]DB entries with no ROM:[/red bold]")
        for e in result.db_only[:50]:
            desc = e.db_entry.description if e.db_entry else ""
            label = f" ({desc})" if desc and desc != e.rom_name else ""
            console.print(f"  [red]•[/red] {e.rom_name}{label}")
        if len(result.db_only) > 50:
            console.print(f"  [dim]... and {len(result.db_only) - 50} more[/dim]")

    if result.missing_metadata_entries:
        console.print("\n[magenta bold]Incomplete metadata:[/magenta bold]")
        tbl = Table(box=box.SIMPLE)
        tbl.add_column("Game")
        tbl.add_column("Missing")
        for e in result.missing_metadata_entries[:30]:
            tbl.add_row(e.rom_name, ", ".join(e.missing_metadata))
        console.print(tbl)
        if len(result.missing_metadata_entries) > 30:
            console.print(f"  [dim]... and {len(result.missing_metadata_entries) - 30} more[/dim]")

    if show_matched and result.matched:
        console.print(f"\n[green]Matched games:[/green] {len(result.matched)}")


# download_log status strings that mean "this slot still has no file" —
# everything fetch-media can stamp on a slot except the two success cases.
_NO_MEDIA_RESULT_STATUSES = frozenset({
    "no_url", "no_match", "no_metadata", "ambiguous", "failed", "aborted",
})


def _write_audit_csv(
    results: list[SystemAuditResult],
    path: Path,
    download_log: Optional[dict] = None,
    before_log: Optional[dict] = None,
    borrow_log: Optional[dict] = None,
) -> None:
    """Write the audit CSV. The media columns stay empty when media weren't checked.

    When ``download_log`` is provided (``(system, game_name) → {slot →
    status_str}``: the same ROM name is on many wheels), extra
    ``{slot}_result`` columns are appended showing what fetch-media did
    to each slot this run: ``downloaded``, ``existing``, ``no_url``,
    ``no_metadata``, ``no_match``, ``ambiguous``, or ``failed``. The existing ``{slot}``
    column already reflects the post-run state (this function runs after
    any downloads complete), so when ``before_log`` is also provided —
    the same shape, captured before downloads started — extra
    ``{slot}_before`` columns are appended so the row shows both sides
    of the change rather than just the after-state. ``borrow_log``
    (``(system, game_name) → platform``) appends ``wheel_borrowed_from``: the
    LaunchBox platform whose version of the game lent its wheel logo.
    """
    with _open_report(path) as f:
        writer = csv.writer(f)
        headers = [
            "system", "rom_name", "in_database", "rom_exists", "ignored",
            "fuzzy_match_to", "fuzzy_score",
            "missing_metadata", "missing_media",
        ] + MEDIA_TYPES
        if download_log is not None:
            headers += [f"{t}_result" for t in MEDIA_TYPES]
        if before_log is not None:
            headers += [f"{t}_before" for t in MEDIA_TYPES]
        if borrow_log is not None:
            headers.append("wheel_borrowed_from")
        writer.writerow(headers)
        fuzzy_by_rom: dict[tuple, tuple] = {}
        for result in results:
            for fm in result.fuzzy_matches:
                fuzzy_by_rom[(result.system_name, fm.rom_name)] = (fm.db_name, f"{fm.score:.2f}")
        for result in results:
            for entry in result.entries:
                fm_info = fuzzy_by_rom.get((result.system_name, entry.rom_name), ("", ""))
                row = [
                    result.system_name,
                    entry.rom_name,
                    entry.in_database,
                    entry.rom_exists,
                    entry.ignored,
                    fm_info[0],
                    fm_info[1],
                    ";".join(entry.missing_metadata),
                    ";".join(entry.media.missing()) if result.media_checked else "",
                ] + [str(getattr(entry.media, t, False)) if result.media_checked else "" for t in MEDIA_TYPES]
                game_key = (result.system_name, entry.rom_name)
                if download_log is not None:
                    game_log = download_log.get(game_key, {})
                    row += [game_log.get(t, "") for t in MEDIA_TYPES]
                if before_log is not None:
                    game_before = before_log.get(game_key, {})
                    row += [game_before.get(t, "") for t in MEDIA_TYPES]
                if borrow_log is not None:
                    row.append(borrow_log.get(game_key, ""))
                writer.writerow(row)

        # Consolidated footer: every game that came up short this run, in
        # one place, instead of scanning every {slot}_result column on
        # every row. `_NO_MEDIA_RESULT_STATUSES` is everything that isn't
        # "we have the file" (downloaded or already-existing). Only
        # written when there's something to report — an empty footer
        # section would just be noise (and extra rows DictReader-style
        # CSV consumers would have to skip even on a clean run).
        if download_log is not None:
            footer_rows = []
            for result in results:
                for entry in result.entries:
                    game_log = download_log.get((result.system_name, entry.rom_name), {})
                    missing_types = [
                        t for t in MEDIA_TYPES
                        if game_log.get(t) in _NO_MEDIA_RESULT_STATUSES
                    ]
                    if missing_types:
                        footer_rows.append([
                            result.system_name, entry.rom_name,
                            ";".join(missing_types),
                        ])
            if footer_rows:
                writer.writerow([])
                writer.writerow(["Games with missing media this run"])
                writer.writerow(["system", "rom_name", "missing_types"])
                for row in footer_rows:
                    writer.writerow(row)


def _write_ledblinky_audit_csv(rows, path: Path) -> None:
    """Write a LEDBlinky coverage audit to a CSV file."""
    fields = ["rom_name", "in_listxml", "has_input", "in_controls_ini", "in_colors_ini", "status",
              "in_library", "wheels", "parent_of"]
    def csv_rows():
        for row in rows:
            yield {
                "rom_name": row.rom_name,
                "in_listxml": row.in_listxml,
                "has_input": row.has_input,
                "in_controls_ini": row.in_controls_ini,
                "in_colors_ini": row.in_colors_ini,
                "status": row.status,
                "in_library": row.in_library,
                "wheels": "; ".join(row.wheels),
                "parent_of": row.parent_of,
            }

    _write_dict_csv(path, fields, csv_rows())


def _write_cleanup_audit_csv(reports, path: Path) -> None:
    """Write a cleanup audit summary to a CSV file."""
    from .cleanup import format_size
    fields = ["category", "label", "safe", "file_count", "total_bytes", "total_size", "oldest", "newest", "location"]
    def csv_rows():
        for r in reports.values():
            import datetime as _dt
            oldest = (
                _dt.datetime.fromtimestamp(r.oldest_mtime).strftime("%Y-%m-%d %H:%M:%S")
                if r.oldest_mtime is not None else ""
            )
            newest = (
                _dt.datetime.fromtimestamp(r.newest_mtime).strftime("%Y-%m-%d %H:%M:%S")
                if r.newest_mtime is not None else ""
            )
            yield {
                "category": r.key,
                "label": r.label,
                "safe": r.safe,
                "file_count": r.count,
                "total_bytes": r.total_bytes,
                "total_size": format_size(r.total_bytes),
                "oldest": oldest,
                "newest": newest,
                "location": r.location,
            }

    _write_dict_csv(path, fields, csv_rows())


def _write_tools_audit_csv(result, path: Path) -> None:
    """Write a tools-audit result to a CSV file."""
    from . import tools_audit as ta
    fields = ["category", "tool_name", "replaced_by", "notes", "path"]
    def csv_rows():
        grouped = result.by_category()
        for category in ta.CATEGORY_ORDER:
            items = grouped.get(category)
            if not items:
                continue
            for finding in items:
                entry = finding.entry
                paths = "; ".join(str(p) for p in finding.matched_executables) if finding.matched_executables else ""
                yield {
                    "category": ta.category_label(category),
                    "tool_name": entry.name,
                    "replaced_by": entry.superseded_by or "",
                    "notes": entry.notes or "",
                    "path": paths,
                }

    _write_dict_csv(path, fields, csv_rows())


# ─── detailed file display helpers ───────────────────────────────────────────

_DETAIL_TYPE_WIDTH = max(12, max(len(t) for t in MEDIA_TYPES) + 2)


def _detail_line(out, label: str, detail, verbose_path: bool, *, missing_note: str = "") -> None:
    """One aligned file line: label, ✓/✗, size, dimensions/length, type, date, path."""
    from rich.text import Text

    line = Text("  ")
    line.append(label.ljust(_DETAIL_TYPE_WIDTH), "cyan")
    if detail is not None and detail.exists:
        line.append("✓  ", "green")
        line.append(f"{detail.size_human:>10}  {detail.detail_str:<16} ")
        line.append(f"{detail.extension:<6}  {detail.modified_str:<16}  ", "dim")
        line.append(str(detail.path) if verbose_path else detail.path.name, "dim")
    else:
        line.append("✗  ", "red")
        line.append("missing".ljust(55), "red")  # the width of the size..date columns
        expected = str(detail.path) if detail is not None else "—"
        if detail is not None and not verbose_path:
            expected = detail.path.name
        line.append(expected + missing_note, "dim")
    out.append(line)


def _print_game_detail(report, *, verbose_path: bool = True) -> None:
    """Print one game's files as aligned lines: what's there, what's missing.

    Plain lines instead of drawn tables: a detailed audit prints tens of
    thousands of games, and laying out two tables each took most of its time."""
    from rich.text import Text

    lines: list = []
    head = Text()
    head.append(report.game_name, "bold cyan")
    head.append(f"  {report.system_name}", "dim")
    lines.append(head)
    about = [p for p in (
        report.db_description,
        f"Year {report.db_year}" if report.db_year else "",
        f"Publisher {report.db_manufacturer}" if report.db_manufacturer else "",
        f"Genre {report.db_genre}" if report.db_genre else "",
        f"Rating {report.db_rating}" if report.db_rating else "",
    ) if p]
    lines.append(Text("  " + (" · ".join(about) if about else "(no database entry)")))
    totals = Text("  On disk ")
    totals.append(report.total_size_human, "green")
    totals.append(f" · Media {len(report.present_media())}/{len(report.media)} · Missing ")
    totals.append(str(len(report.missing_media())), "red" if report.missing_media() else "green")
    lines.append(totals)

    _detail_line(lines, "ROM", report.rom if report.rom else None, verbose_path)
    for mt in MEDIA_TYPES:
        detail = report.media.get(mt)
        note = "  (only a SpinDoctor placeholder)" if detail is not None and detail.placeholder else ""
        _detail_line(lines, mt, detail, verbose_path, missing_note=note)
    console.print(Text("\n").join(lines), soft_wrap=True)


def _print_detailed_section(
    all_results: "list[SystemAuditResult]",
    config: Config,
) -> None:
    """Print per-file detail for all games that need attention."""
    from .audit import SystemRoms
    from .fileinfo import scan_file, scan_game
    from .placeholders import PlaceholderIndex

    needs_attention = [
        (result.system_name, entry)
        for result in all_results
        for entry in result.entries
        if entry.needs_attention
    ]

    if not needs_attention:
        console.print("\n[green]No games need attention.[/green]")
        return

    console.print(
        f"\n[bold]Detailed file report[/bold] — "
        f"[cyan]{len(needs_attention)}[/cyan] game(s) needing attention\n"
    )

    with _make_progress() as prog:
        task = prog.add_task("Scanning files...", total=len(needs_attention))
        reports = []
        # ROM paths are already authoritative in the audit entries below.
        no_rediscovery = SystemRoms({})
        # One index for the whole report: each media folder's stand-in list is
        # read once, not once per file looked for.
        standins = PlaceholderIndex()
        for sys_name, entry in needs_attention:
            prog.update(task, description=f"[dim]{entry.rom_name[:40]}[/dim]")
            report = scan_game(
                entry.rom_name,
                sys_name,
                Path(config.roms_dir),
                config.media_dir,
                db_entry=entry.db_entry,
                config=config,
                roms=no_rediscovery,
                standins=standins,
            )
            if entry.rom_path is not None:
                # Use the audited file even if a stale copy exists in the old folder.
                report.rom = scan_file(entry.rom_path, "rom")
            else:
                report.rom = None  # Legacy discovery must not contradict the audit.
            reports.append(report)
            prog.advance(task)

    for report in reports:
        _print_game_detail(report)
        console.print()


# ─── inspect ──────────────────────────────────────────────────────────────────

@cli.command("inspect")
@_single_system_option("--system", "-s", required=True, help="System to inspect.")
@click.option("--game", "-g", default=None,
              help="Single game (ROM stem) to inspect.")
@click.option("--all", "all_games", is_flag=True,
              help="Inspect every game in the system.")
@click.option("--format", "fmt", default="table",
              type=click.Choice(["table", "csv"]),
              help="Output format.")
@click.option("--output", "-o", type=click.Path(dir_okay=False), default=None,
              help="Write CSV output to this file.")
@click.option("--no-path", is_flag=True,
              help="Show only filenames rather than full paths (less wide).")
def inspect(system, game, all_games, fmt, output, no_path):
    """Show detailed per-file information for one game or a whole system.

    \b
    For every game, shows:
      ROM    — path, file size, extension, last modified
      MEDIA  — per type: exists, size, image dimensions, video length,
               extension, last modified, full path

    \b
    Examples:
      # Single game deep-dive
      spindoctor inspect --system MAME --game 1942

      # The games of SNES that miss something: without --game or --all
      spindoctor inspect --system SNES

      # Export full file manifest to CSV
      spindoctor inspect --system MAME --all --format csv --output D:\\mame_files.csv
    """
    config = _checked_cfg()

    from .fileinfo import scan_game
    from .audit import find_system_roms
    from .placeholders import PlaceholderIndex

    db = load_database(system, config.databases_dir)
    db_games = db.games()

    # Determine which games to inspect
    if game:
        game_names = [game]
    elif all_games:
        game_names = sorted(db_games.keys())
    else:
        # needs-attention: run a quick audit, pick games with issues
        from .audit import audit_system

        result = audit_system(system, config, check_media_flag=True)
        game_names = [e.rom_name for e in result.entries if e.needs_attention]
        if not game_names:
            console.print("[green]No games need attention in this system.[/green]")
            return

    if not game_names:
        console.print("[yellow]No games to inspect.[/yellow]")
        return

    console.print(
        f"Scanning [cyan]{len(game_names)}[/cyan] game(s) in "
        f"[bold]{system}[/bold]…"
    )

    reports = []
    roms = find_system_roms(system, config, list(dict.fromkeys([*db_games, *game_names])))
    standins = PlaceholderIndex()
    with _make_progress(count=True) as prog:
        task = prog.add_task("Reading files...", total=len(game_names))
        for name in game_names:
            prog.update(task, description=f"[dim]{name[:45]}[/dim]")
            reports.append(
                scan_game(
                    name, system,
                    Path(config.roms_dir),
                    config.media_dir,
                    db_entry=db_games.get(name),
                    config=config,
                    roms=roms,
                    standins=standins,
                )
            )
            prog.advance(task)

    if fmt == "csv":
        path = Path(output) if output else None
        _write_inspect_csv(reports, path)
        if path:
            console.print(f"[green]Saved:[/green] {path}")
        return

    # Table output
    for report in reports:
        _print_game_detail(report, verbose_path=not no_path)
        console.print()

    # Footer summary
    total_rom = sum(1 for r in reports if r.rom and r.rom.exists)
    total_size = sum(r.total_size_bytes for r in reports)
    from .fileinfo import human_size
    size_str = human_size(total_size)
    missing_counts: dict[str, int] = {mt: 0 for mt in MEDIA_TYPES}
    for r in reports:
        for mt in r.missing_media():
            missing_counts[mt] += 1

    summary_tbl = Table(title="Inspect Summary", box=box.ROUNDED)
    summary_tbl.add_column("Stat", style="cyan")
    summary_tbl.add_column("Value", justify="right")
    summary_tbl.add_row("Games inspected", str(len(reports)))
    summary_tbl.add_row("ROMs on disk", str(total_rom))
    summary_tbl.add_row("Total on-disk size", size_str)
    for mt, n in missing_counts.items():
        if n:
            summary_tbl.add_row(f"Missing {mt}", f"[red]{n}[/red]")
    console.print(summary_tbl)


def _write_inspect_csv(reports, path) -> None:
    """Write a detailed per-file CSV from a list of GameFileReport objects."""
    rows = []
    for r in reports:
        base = {
            "system": r.system_name,
            "game": r.game_name,
            "db_name": r.db_name,
            "db_description": r.db_description,
            "db_year": r.db_year,
            "db_manufacturer": r.db_manufacturer,
            "db_genre": r.db_genre,
            "db_rating": r.db_rating,
        }
        # ROM row
        rom = r.rom
        rows.append({
            **base,
            "file_category": "rom",
            "media_type": "rom",
            "exists": rom.exists if rom else False,
            "path": str(rom.path) if rom else "",
            "filename": rom.path.name if rom else "",
            "extension": rom.extension if rom else "",
            "size_bytes": rom.size_bytes if rom and rom.exists else "",
            "size_human": rom.size_human if rom and rom.exists else "",
            "width": "",
            "height": "",
            "dimensions": "",
            "duration_seconds": "",
            "duration_human": "",
            "modified": rom.modified_str if rom else "",
        })
        # Media rows
        for mt in MEDIA_TYPES:
            d = r.media.get(mt)
            rows.append({
                **base,
                "file_category": "media",
                "media_type": mt,
                "exists": d.exists if d else False,
                "path": str(d.path) if d else "",
                "filename": d.path.name if d else "",
                "extension": d.extension if d else "",
                "size_bytes": d.size_bytes if d and d.exists else "",
                "size_human": d.size_human if d and d.exists else "",
                "width": d.width if d and d.width else "",
                "height": d.height if d and d.height else "",
                "dimensions": d.dimensions if d and d.exists else "",
                "duration_seconds": (
                    f"{d.duration_seconds:.2f}"
                    if d and d.duration_seconds is not None else ""
                ),
                "duration_human": d.duration_human if d and d.exists else "",
                "modified": d.modified_str if d and d.exists else "",
            })

    columns = [
        "system", "game", "db_name", "db_year", "db_manufacturer",
        "db_genre", "db_rating", "file_category", "media_type", "exists",
        "filename", "extension", "size_bytes", "size_human",
        "width", "height", "dimensions",
        "duration_seconds", "duration_human",
        "modified", "path",
    ]

    if path:
        _write_dict_csv(path, columns, rows, extrasaction="ignore")
    else:
        # Print CSV to stdout
        import io
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        console.print(buf.getvalue())


# ─── find-dupes / find-misplaced ─────────────────────────────────────────────

@cli.command("find-dupes")
@_system_options
@click.option("--cross-systems", is_flag=True,
              help="Also report titles that appear under more than one system.")
@click.option("--by-content", is_flag=True,
              help="Hash file bytes (slow) to catch identical files renamed differently. "
                   "SNES copier, iNES and fwNES headers are left out.")
def find_dupes(system, all_systems, cross_systems, by_content):
    """Scan for duplicated games within a system (and optionally across systems).

    \b
    Two ROMs are considered duplicates by default when their stems
    collapse to the same normalized title (region/version/disc tags
    stripped). Use --by-content to additionally pair files that share
    bytes, apart from a ROM header; --cross-systems to find a title filed
    under multiple systems.
    """
    from .dupes import find_cross_system_duplicates, find_duplicates_in_system

    config = _checked_cfg()
    systems = _resolve_systems(config, system, all_systems)

    total = unread = 0
    for sys_name in systems:
        unreadable: list[Path] = []
        groups = find_duplicates_in_system(sys_name, config, by_content=by_content, unreadable=unreadable)
        unread += len(unreadable)
        for p in unreadable:
            console.print(f"[red]![/red] Could not read: [dim]{escape(str(p))}[/dim]")
        if not groups:
            if not unreadable:
                console.print(f"[green]✓[/green] {escape(sys_name)}: no duplicates")
            continue
        console.print(Panel(f" {sys_name} — {len(groups)} duplicate group(s) ",
                            style="bold yellow"))
        for g in groups:
            label = "title" if g.reason == "title" else f"sha1:{g.key}"
            console.print(f"  [cyan]{label}[/cyan] [dim]({g.count} files)[/dim]")
            for p in g.files:
                note = " [dim](ROM header ignored)[/dim]" if p in g.headers_ignored else ""
                console.print(f"    [yellow]·[/yellow] {escape(str(p))}{note}")
        total += len(groups)

    if cross_systems and len(systems) > 1:
        matches = find_cross_system_duplicates(systems, config)
        if matches:
            console.print(Panel(
                f" cross-system — {len(matches)} title(s) in multiple folders ",
                style="bold magenta"))
            for m in matches:
                console.print(f"  [cyan]{m.key}[/cyan] [dim]→ {', '.join(m.systems)}[/dim]")
                for sys_name, p in m.occurrences:
                    console.print(f"    [yellow]·[/yellow] [dim]{sys_name}:[/dim] {escape(str(p))}")
            total += len(matches)
        else:
            console.print("[green]✓[/green] no cross-system overlap")

    if total == 0:
        _print_nothing_found("No duplicates found", "no duplicates detected.", unread)
    else:
        console.print(f"\n[yellow]{total}[/yellow] duplicate group(s) total."
                      + (f" {unread} file(s) weren't checked (named above)." if unread else ""))


@cli.command("find-misplaced")
@_system_options
@click.option("--apply", "apply_moves_flag", is_flag=True,
              help="Move each misplaced ROM that only one wheel takes into that "
                   "wheel's folder. Writes a manifest so the change can be undone.")
@click.option("--undo", is_flag=True,
              help="Reverse the most recent --apply manifest.")
@click.option("--manifest", "manifest_name", default=None, metavar="FILE", help=_NAMED_RECORD_HELP)
@click.option("--verbose", is_flag=True,
              help="Print full source → destination path for each file moved.")
def find_misplaced(system, all_systems, apply_moves_flag, undo, manifest_name, verbose):
    """Scan for ROMs whose extension doesn't match the folder's system.

    \b
    Surfaces files that probably belong to a different platform — e.g. a
    .nes inside the snes folder. Generic containers (.zip, .iso, .bin)
    are skipped because they're ambiguous on inspection alone, and so are
    games the wheel's database lists and files a PC game installed. A
    system SpinDoctor doesn't know is judged by its RocketLauncher
    emulator. Each finding lists the wheels on this cabinet that *do*
    take the extension.

    \b
    Examples:
      spindoctor find-misplaced --all
      spindoctor find-misplaced --system snes --apply
      spindoctor find-misplaced --undo
    """
    from .misplaced import (
        apply_moves, find_latest_misplaced_manifest,
        find_misplaced_in_system, undo_moves,
    )

    if manifest_name and not undo:
        raise click.UsageError("--manifest names the run to undo; use it with --undo.")

    config = _checked_cfg()

    if undo:
        roms_dir = Path(config.roms_dir)
        manifest = (_record_to_undo(manifest_name, roms_dir) if manifest_name
                    else find_latest_misplaced_manifest(roms_dir))
        if not manifest:
            console.print("[yellow]No misplaced-move manifest to undo.[/yellow]")
            return
        _check_undo_record(manifest, "moves", "src", "dest")
        console.print(f"Reverting {manifest.name}")
        summary = undo_moves(manifest)
        console.print(
            f"[green]+[/green] reverted {summary['reverted']} move(s)"
        )
        for err in summary["errors"]:
            err_console.print(f"  [red]✗[/red] {err}")
        if summary["errors"]:
            sys.exit(1)
        return

    systems = _resolve_systems(config, system, all_systems)
    known = get_systems(config)

    total = 0
    all_items = []
    for sys_name in systems:
        items = find_misplaced_in_system(sys_name, config, known_systems=known)
        if not items:
            console.print(f"[green]✓[/green] {sys_name}: nothing misplaced")
            continue
        console.print(Panel(
            f" {sys_name} — {len(items)} misplaced ROM(s) ", style="bold yellow"))
        tbl = Table(box=box.SIMPLE)
        tbl.add_column("File", style="yellow")
        tbl.add_column("Ext")
        tbl.add_column("Likely belongs to", style="cyan")
        for m in items:
            try:
                rel = m.path.relative_to(Path(config.roms_dir) / sys_name)
            except ValueError:
                rel = m.path
            tbl.add_row(str(rel), m.extension,
                        ", ".join(m.suggested_systems[:4]) or "—")
        console.print(tbl)
        total += len(items)
        all_items.extend(items)

    if total == 0:
        _print_nothing_found("No misplaced ROMs found", "every ROM lives in a matching folder.")
        return

    console.print(f"\n[yellow]{total}[/yellow] misplaced ROM(s) total.")

    if not apply_moves_flag:
        console.print(
            "[dim]Re-run with[/dim] [cyan]--apply[/cyan] [dim]to move the ones "
            "that only one wheel takes into its folder.[/dim]"
        )
        return

    result, manifest = apply_moves(all_items, config)
    console.print(f"\n[green]✓[/green] moved {len(result.moved)} file(s)")
    for src, dest in result.moved:
        if verbose:
            console.print(f"  [dim]·[/dim] {src}\n     → {dest}")
        else:
            console.print(f"  [dim]·[/dim] {src.name} → {dest.parent.name}/")
    if result.skipped:
        console.print(f"[yellow]⚠[/yellow] skipped {len(result.skipped)}:")
        for path, reason in result.skipped:
            console.print(f"  [dim]·[/dim] {path.name} — {reason}")
    if manifest:
        console.print(
            f"\nManifest: {manifest.name}\n"
            f"Run [cyan]spindoctor find-misplaced --undo[/cyan] to revert."
        )


@cli.command("curate")
@_system_options
@click.option("--regions", default=None,
              help="Comma-separated regions to put first (e.g. 'USA,Japan'). "
                   "The rest of config.region_preferences follows them.")
@click.option("--include-proto", is_flag=True,
              help="Treat prototypes/demos/betas as eligible candidates instead "
                   "of always retiring them.")
@click.option("--prefer-revision", type=click.Choice(["latest", "oldest"]),
              default="latest", show_default=True,
              help="Whether to keep the highest or lowest revision label.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the plan. Without this flag, curate only prints "
                   "the table.")
@click.option("--action", type=click.Choice(["archive", "delete"]),
              default="archive", show_default=True,
              help="What to do with retired ROMs. 'archive' moves them under "
                   "a _retired folder beside each file and writes a manifest. "
                   "'delete' removes them permanently (no undo).")
@click.option("--yes", is_flag=True,
              help="Skip the confirmation prompt for --action delete.")
@click.option("--files-from", "files_from", default=None, metavar="FILE",
              type=click.Path(exists=True, dir_okay=False),
              help="Retire only the files listed in FILE, one full path per line. "
                   "A file the plan no longer retires stays.")
@click.option("--undo", is_flag=True,
              help="Reverse the most recent archive run, every system it covered. "
                   "With --system, only that system's most recent one.")
@click.option("--manifest", "manifest_file", default=None, metavar="FILE",
              help="With --undo: reverse this manifest (a name from --list-manifests "
                   "or a path) instead of the most recent run.")
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List curation manifests on disk and exit.")
@click.option("--verbose", is_flag=True,
              help="Print the full path for each archived or deleted file.")
def curate(system, all_systems, regions, include_proto, prefer_revision,
           apply_changes, action, yes, files_from, undo, manifest_file,
           list_manifests_flag, verbose):
    """Curate region/version variants — keep the best, retire the rest.

    \b
    Groups every ROM in a system by its normalized title, then picks one
    canonical variant per game using region preferences and revision
    rules. Other variants are listed as candidates for archive (default)
    or delete.

    \b
    A copy the wheel lists is kept before one it doesn't, whatever its region,
    because the wheel starts that one. Ignored games, files unticked in the
    GUI's preview (curate_keep_files), and translations are left alone.

    \b
    Examples:
      spindoctor curate --system NES                    :: dry-run
      spindoctor curate --all --regions USA,Japan
      spindoctor curate --system NES --apply            :: archive losers
      spindoctor curate --system NES --apply --action delete --yes
      spindoctor curate --undo                         :: the whole last run
      spindoctor curate --undo --system NES            :: only NES's last one
      spindoctor curate --undo --manifest curate-20260612_101500.json
      spindoctor curate --list-manifests
    """
    from .audit import RomPathIndex
    from .curate import (
        CURATION_DIR, apply_curation, curate_system, describe_manifest, latest_run_manifests,
        limit_to, list_manifests, manifest_summary, parse_regions, region_order,
    )
    from .database import DatabaseParseError

    if manifest_file and not undo:
        raise click.UsageError("--manifest only works with --undo.")

    # ── --list-manifests ──────────────────────────────────────────────────────
    if list_manifests_flag:
        manifests = list_manifests()
        if not manifests:
            console.print(
                f"[yellow]No curation manifests under {CURATION_DIR}.[/yellow]"
            )
            return
        tbl = Table(title="Curation manifests", box=box.SIMPLE)
        tbl.add_column("Manifest", style="cyan")
        tbl.add_column("System")
        tbl.add_column("Action")
        tbl.add_column("Files", justify="right")
        for m in manifests:
            info = manifest_summary(m)
            tbl.add_row(
                m.name,
                info["system"] or "[dim]?[/dim]",
                info["action"] or "[dim]?[/dim]",
                str(info["count"]),
            )
        console.print(tbl)
        return

    # ── --undo ────────────────────────────────────────────────────────────────
    if undo:
        from .curate import undo_curation
        if manifest_file:
            path = Path(manifest_file)
            if not path.is_file():
                path = CURATION_DIR / path.name
            if not path.is_file():
                raise click.ClickException(
                    f"{manifest_file} isn't there. It may have been undone already; "
                    "curate --list-manifests shows the ones left.")
            manifests = [path]
        else:
            manifests = latest_run_manifests(system or "")
        if not manifests:
            console.print("[yellow]No curation manifest to undo"
                          + (f" for {escape(system)}" if system else "") + ".[/yellow]")
            return
        reverted, failed = 0, False
        for manifest in manifests:
            console.print(f"Reverting {manifest.name}: {escape(describe_manifest(manifest))}")
            try:
                summary = undo_curation(manifest)
            except (OSError, ValueError) as exc:
                failed = True
                err_console.print(f"  [red]✗[/red] {escape(str(exc))}")
                continue
            reverted += summary["reverted"]
            for err in summary["errors"]:
                failed = True
                err_console.print(f"  [red]✗[/red] {escape(err)}")
        console.print(f"[green]+[/green] reverted {reverted} archive(s)")
        if failed:
            sys.exit(1)
        return

    # ── plan path ─────────────────────────────────────────────────────────────
    config = _checked_cfg()

    if regions:
        prefs = parse_regions(regions)
        if not prefs:
            err_console.print("[red]--regions resolved to no entries.[/red]")
            sys.exit(1)
    else:
        prefs = []
    prefs = region_order(prefs, config)

    only_files = None
    if files_from:
        from ._text import read_windows_text

        only_files = [line.strip() for line in read_windows_text(Path(files_from)).splitlines() if line.strip()]

    systems = _resolve_systems(config, system, all_systems)
    prefer_latest = prefer_revision == "latest"

    console.print(Panel(
        f" curate — regions: {', '.join(prefs)} | revision: {prefer_revision} "
        f"| proto: {'kept' if include_proto else 'excluded'} ",
        style="bold blue",
    ))

    if apply_changes and action == "delete" and not yes:
        if not click.confirm(
            "Action is DELETE. Retired ROMs will be removed permanently with "
            "no undo. Continue?",
            default=False,
        ):
            console.print("[yellow]Canceled.[/yellow]")
            return

    total_retire = 0
    grand_archived = 0
    grand_deleted = 0
    grand_skipped: list[tuple[Path, str]] = []
    manifests: list[Path] = []
    run_id = uuid.uuid4().hex
    rom_index = RomPathIndex(config)

    for sys_name in systems:
        try:
            groups = curate_system(
                sys_name,
                config,
                preferences=prefs,
                prefer_revision_latest=prefer_latest,
                prefer_no_proto=not include_proto,
                rom_index=rom_index,
            )
        except (DatabaseParseError, OSError) as exc:
            _mark_failed()
            err_console.print(
                f"[red]✗[/red] {escape(sys_name)}: left alone, because its database or ROM folder (or that "
                f"of a wheel with the same ROMs) can't be read. {escape(str(exc))}")
            continue
        spared = [path.name for g in groups for path in g.spared]
        if spared:
            console.print(
                f"[dim]{sys_name}: {len(spared)} file(s) stay because you unticked them in the "
                f"preview: {escape(', '.join(spared))}[/dim]")
        groups = [g for g in groups if g.retire]
        if only_files is not None:
            groups, only_files = limit_to(groups, only_files)
        if not groups:
            console.print(f"[green]✓[/green] {sys_name}: nothing to curate")
            continue

        console.print(Panel(
            f" {sys_name} — {len(groups)} group(s), "
            f"{sum(len(g.retire) for g in groups)} retirement(s) ",
            style="bold yellow",
        ))
        tbl = Table(box=box.SIMPLE)
        tbl.add_column("Title", style="cyan", overflow="fold")
        tbl.add_column("Keep", style="green", overflow="fold")
        tbl.add_column("Retire", style="yellow", overflow="fold")
        tbl.add_column("Reason", style="dim", overflow="fold")
        for g in groups:
            retire_names = "\n".join(p.name for p in g.retire)
            reason_lines = "\n".join(
                g.reasons.get(p.name, "") for p in g.retire
            )
            # "[b1]" and "[!]" are the names' own, not markup.
            tbl.add_row(*map(escape, (g.title, g.keep.name, retire_names, reason_lines)))
        console.print(tbl)
        total_retire += sum(len(g.retire) for g in groups)

        if not apply_changes:
            continue

        result, manifest = apply_curation(
            groups, config, sys_name, action=action, run_id=run_id,
        )
        if action == "archive":
            grand_archived += len(result.archived)
            for src, dest in result.archived:
                if verbose:
                    console.print(
                        f"  [green]+[/green] archived {escape(str(src))}\n     → {escape(str(dest))}"
                    )
                else:
                    console.print(
                        f"  [green]+[/green] archived {escape(src.name)} -> "
                        f"{dest.parent.name}/{escape(dest.name)}"
                    )
        else:
            grand_deleted += len(result.deleted)
            for path in result.deleted:
                if verbose:
                    console.print(f"  [red]-[/red] deleted {escape(str(path))}")
                else:
                    console.print(f"  [red]-[/red] deleted {escape(path.name)}")
        if result.skipped:
            grand_skipped.extend(result.skipped)
            for path, reason in result.skipped:
                _mark_failed()
                err_console.print(f"  [yellow]⚠[/yellow] {escape(path.name)} — {escape(reason)}")
        if manifest:
            manifests.append(manifest)

    if only_files:
        if apply_changes:
            _mark_failed()
        err_console.print(
            f"\n[yellow]{len(only_files)} file(s) stay, because something changed since the list was "
            f"made, or other files of the same disc aren't on it:[/yellow] {escape(', '.join(path.name for path in only_files))}")
    if total_retire == 0:
        _print_nothing_found("Nothing to curate", "nothing to curate.")
        return

    if not apply_changes:
        console.print(
            f"\n[yellow]{total_retire}[/yellow] retirement(s) would be "
            f"applied. Re-run with [cyan]--apply[/cyan] to "
            f"{action} them."
        )
        return

    console.print(
        ("\n[yellow]⚠[/yellow] curation finished with problems — " if grand_skipped
         else "\n[green]✓[/green] curation complete — ")
        + f"archived {grand_archived}, deleted {grand_deleted}, "
        f"skipped {len(grand_skipped)}."
    )
    if manifests:
        console.print(
            f"Manifest{'s' if len(manifests) > 1 else ''}: "
            f"{', '.join(m.name for m in manifests)}\n"
            f"Run [cyan]spindoctor curate --undo[/cyan] to revert"
            + (f" all {len(manifests)} systems." if len(manifests) > 1 else ".")
        )



# ─── find-orphan-media / check-discs / verify / stats ────────────────────────

@cli.command("find-orphan-media")
@_system_options
@click.option("--apply", "apply_changes", is_flag=True,
              help="Delete the reported orphans (irreversible, no undo). "
                   "Default: dry-run preview.")
@click.option("--files-from", "files_from", default=None, metavar="FILE",
              type=click.Path(exists=True, dir_okay=False),
              help="Only the files listed in FILE, one full path per line. "
                   "One that is no longer an orphan stays.")
@click.option("--yes", is_flag=True, help="With --apply: delete without asking.")
@click.option("--json", "as_json", is_flag=True, help="Print the orphans as JSON. Deletes nothing.")
@click.option("--verbose", is_flag=True,
              help="Print the full path of each file as it is deleted.")
def find_orphan_media(system, all_systems, apply_changes, files_from, yes, as_json, verbose):
    """Find media files whose game no longer exists in DB or ROMs.

    \b
    Walks Media/<system>/{Wheel,Backgrounds,Artwork1..3,Video,Sound,Themes}
    and reports each file whose stem isn't a known game. Files of games that
    are only hidden, of a listed clone's parent, and videos another wheel plays
    from this folder are kept. A wheel whose database or ROM folder is missing
    (an unplugged drive, say) is skipped: all its media would look orphaned.
    With --apply, removes the orphan files (this is destructive; no undo).
    """
    from .orphan_media import MediaUse, delete_orphans, find_orphan_media as _find

    if as_json and apply_changes:
        raise click.UsageError("--json only lists; use it without --apply.")
    config = _checked_cfg()
    if as_json:
        use = MediaUse(config)
        reports = [_find(name, config, use)
                   for name in _systems_for_json(config, system, all_systems, with_main_menu=True)]
        click.echo(json.dumps([{
            "system": r.system, "skipped": r.skipped, "videos_skipped": r.videos_skipped,
            "files": [{"type": o.media_type, "path": str(o.path)} for o in r.orphans],
        } for r in reports]))
        return
    only = None
    if files_from:
        from ._text import read_windows_text

        only = {line.strip() for line in read_windows_text(Path(files_from)).splitlines() if line.strip()}
    systems = _resolve_systems(config, system, all_systems, with_main_menu=True)

    grand_total = 0
    skipped = _wheels_skipped()
    pending_delete: list = []
    use = MediaUse(config)
    for sys_name in systems:
        report = _find(sys_name, config, use)
        if report.skipped:
            skipped += 1
            err_console.print(f"[yellow]Skipping {escape(sys_name)}: {escape(report.skipped)}. "
                              "Its media can't be told from orphans.[/yellow]")
            continue
        if report.videos_skipped:
            skipped += 1
            err_console.print(f"[yellow]Skipping {escape(sys_name)}'s videos: "
                              f"{escape(report.videos_skipped)}.[/yellow]")
        if only is not None:
            report.orphans = [o for o in report.orphans if str(o.path) in only]
            only -= {str(o.path) for o in report.orphans}
            report.by_type = Counter(o.media_type for o in report.orphans)
        if not report.orphans:
            console.print(f"[green]✓[/green] {sys_name}: no orphan media")
            continue
        console.print(Panel(
            f" {sys_name} — {len(report.orphans)} orphan(s) ", style="bold yellow"))
        tbl = Table(box=box.SIMPLE)
        tbl.add_column("Type", style="cyan")
        tbl.add_column("File", style="yellow")
        for o in report.orphans:
            try:
                rel = o.path.relative_to(config.media_dir / sys_name)
            except ValueError:
                rel = o.path
            tbl.add_row(o.media_type, str(rel))
        console.print(tbl)
        breakdown = ", ".join(f"{k}: {v}" for k, v in report.by_type.items())
        console.print(f"  [dim]{breakdown}[/dim]")
        grand_total += len(report.orphans)
        pending_delete.extend(report.orphans)

    if only:
        if apply_changes:
            _mark_failed()
        err_console.print(f"\n[yellow]{len(only)} file(s) on the list stay, because they are gone or belong to a "
                          f"game now:[/yellow] {escape(', '.join(Path(p).name for p in sorted(only)))}")
    if grand_total == 0:
        console.print(f"\n[yellow]No orphan media found, but {skipped} wheel(s) weren't fully checked.[/yellow]"
                      if skipped else "\n[green]Clean — no orphan media.[/green]")
        if apply_changes and skipped:
            _mark_failed()
        return

    console.print(f"\n[yellow]{grand_total}[/yellow] orphan(s) total.")
    if not apply_changes:
        if verbose:
            for o in pending_delete:
                console.print(f"  [yellow]would delete:[/yellow] {o.path}")
        console.print(
            "[dim]Re-run with[/dim] [cyan]--apply[/cyan] [dim]to remove "
            "them (irreversible).[/dim]"
        )
        return

    if not yes and not click.confirm(f"Permanently delete {grand_total} file(s)/folder(s)?",
                                     default=False):
        console.print("[yellow]Canceled.[/yellow]")
        return
    if verbose:
        for o in pending_delete:
            console.print(f"  [red]-[/red] {o.path}")
    deleted, errors = delete_orphans(pending_delete)
    console.print(f"[green]✓[/green] deleted {deleted}")
    for e in errors:
        err_console.print(f"  [red]✗[/red] {e}")
    if errors or skipped:
        _mark_failed()


@cli.command("check-discs")
@_system_options
def check_discs_cmd(system, all_systems):
    """Check multi-disc games, .m3u playlists and .cue/.gdi disc sheets.

    \b
    Per wheel, in its RocketLauncher Rom_Path folders (else <roms_dir>/<system>):
      • every (Disc N) file has its (Disc 1..N-1) files, in the same folder
        or another one
      • every .m3u line resolves to a file that exists on disk
      • every .cue FILE line and .gdi track line names a file that is there
        (FAIL; WARN for a name in another case or with spaces but no
        quotes), a .gdi lists as many tracks as its first line says, and no
        .cue track starts past the end of its file (WARN: a cut-short dump)
      • INFO: games the wheel lists once per disc, disk or side
        ("Game (Disc 1)", "Game (Disc 2)"), with how to show each game once
    Report only: nothing is changed.
    """
    from .audit import RomPathIndex
    from .discs import check_discs

    config = _checked_cfg()
    systems = _resolve_systems(config, system, all_systems)
    rom_index = RomPathIndex(config)
    styles = {"fail": "red", "warn": "yellow"}

    total_issues = total_per_disc = 0
    for sys_name in systems:
        report = check_discs(sys_name, config, rom_index=rom_index)
        if not report.issues and not report.per_disc:
            console.print(
                f"[green]✓[/green] {escape(sys_name)}: "
                f"{report.games_checked} game(s), "
                f"{report.playlists_checked} playlist(s), "
                f"{report.sheets_checked} sheet(s) — all good"
            )
            continue
        heading = []
        if report.issues:
            heading.append(f"{len(report.issues)} disc issue(s)")
        if report.per_disc:
            heading.append(f"{len(report.per_disc)} game(s) listed once per disc")
        console.print(Panel(
            f" {escape(sys_name)} — {', '.join(heading)} ",
            style="bold yellow" if report.issues else "bold cyan"))
        for issue in report.issues:
            style = styles.get(issue.level, "yellow")
            console.print(
                f"  [{style}]{issue.level.upper()}[/{style}] [cyan]{issue.kind}[/cyan] "
                f"[dim]{escape(str(issue.location))}[/dim]"
            )
            console.print(f"      {escape(issue.detail)}")
        if report.per_disc:
            entries = sum(len(g.entries) for g in report.per_disc)
            console.print(
                f"  [cyan]INFO[/cyan] {len(report.per_disc)} game(s) listed once per disc, "
                f"disk or side ({entries} entries):"
            )
            for game in report.per_disc:
                line = f"      {escape(game.base)}: {escape(', '.join(game.parts))}"
                if game.playlist:
                    line += f" [dim](later discs already in {escape(game.playlist)})[/dim]"
                console.print(line)
            console.print(f"      [dim]{escape(report.one_entry_hint)}[/dim]")
        total_issues += len(report.issues)
        total_per_disc += len(report.per_disc)

    if total_issues == 0 and total_per_disc == 0:
        _print_nothing_found("No disc problems found", "all multi-disc layouts are intact.")
        return
    parts = []
    if total_issues:
        parts.append(f"[yellow]{total_issues}[/yellow] disc issue(s)")
    if total_per_disc:
        parts.append(f"[cyan]{total_per_disc}[/cyan] game(s) listed once per disc")
    console.print("\n" + ", ".join(parts) + " total.")


@cli.command("check-archive-ext")
@_single_system_option("--system", "-s", default=None,
              help="Scan a single system by name.")
@click.option("--all", "all_systems", is_flag=True,
              help="Scan every configured system.")
def check_archive_ext(system, all_systems):
    """Find ROM archives that RocketLauncher unpacks but can't find a game in.

    \b
    For each .zip / .7z / .rar in the system ROM directory that RocketLauncher
    unpacks, peeks inside and looks for a file whose extension is in the
    emulator's Rom_Extension list. Without one, RocketLauncher stops with
    "No valid roms found in the archive" or "Could not find ... inside the
    archive with any defined Rom Extensions".

    Archives the emulator opens itself (MAME and others) are left alone: 7z is
    off for the wheel, or the emulator's module doesn't unpack. So are wheels
    with Skip Checks on.

    \b
    Common causes:
      • RVZ (Dolphin compressed format) — requires Dolphin 5.0-12188+
      • CHD — verify the correct emulator module supports CHD for that system

    Read-only — never modifies any file.
    """
    from .archive_scan import UnpackRules, scan_system_archive_extensions

    config = _checked_cfg()
    systems = _resolve_systems(config, system, all_systems)

    rl_dir = Path(config.rocketlauncher_dir) if getattr(config, "rocketlauncher_dir", None) else None
    rules = UnpackRules(rl_dir) if rl_dir and rl_dir.is_dir() else None

    total_mismatches = 0
    total_opened = 0
    total_left = 0
    unread = 0

    for sys_name in systems:
        rom_dir = Path(config.roms_dir) / sys_name
        result = scan_system_archive_extensions(
            sys_name, rom_dir, rules.for_system(sys_name) if rules else None)
        opened = result.archives_scanned - result.archives_not_unpacked
        total_opened += opened
        total_left += result.archives_not_unpacked

        if result.archives_scanned == 0:
            continue

        if opened == 0:
            console.print(
                f"[dim]– {sys_name}: {result.archives_scanned} archive(s), "
                f"RocketLauncher doesn't look inside[/dim]"
            )
            continue

        if not result.has_mismatches and not result.scan_errors:
            console.print(f"[green]✓[/green] {sys_name}: {opened} archive(s), a game file in each")
            continue

        console.print(Panel(f" {sys_name} ", style="bold blue"))

        if rules is None:
            console.print(
                "  [yellow]RocketLauncher config not found — "
                "listing all inner extensions for review[/yellow]"
            )

        for m in result.mismatches:
            inner_str = ", ".join(f".{e}" for e in m.inner_extensions) or "no file with an extension"
            console.print(f"  [yellow]·[/yellow] [cyan]{escape(m.archive_name)}[/cyan]\n"
                          f"      inner: {inner_str}")
            if rules is not None:
                wanted = ", ".join(f".{e}" for e in m.accepted_extensions) or "nothing but archives"
                console.print(f"      Rom_Extension has: [cyan]{wanted}[/cyan]")
        total_mismatches += len(result.mismatches)

        unread += len(result.scan_errors)
        for err in result.scan_errors:
            console.print(f"  [red]![/red] Could not read archive: [dim]{escape(err)}[/dim]")

    console.print()
    if total_left:
        console.print(f"[dim]{total_left} archive(s) not opened: RocketLauncher doesn't look inside them.[/dim]")
    if rules is None:
        console.print(f"{total_opened} archive(s) listed.")
    elif total_mismatches == 0:
        each = f"a game file in each of the {total_opened - unread} archive(s) RocketLauncher unpacks"
        _print_nothing_found(f"There is {each}", f"{each}.", unread)
    else:
        console.print(
            f"[yellow]{total_mismatches}[/yellow] of {total_opened} archive(s) RocketLauncher unpacks "
            f"hold no file it accepts."
            + (f" {unread} archive(s) weren't checked (named above)." if unread else "") + "\n"
            "If the emulator can open one of the files inside, add its extension to "
            "[cyan]Rom_Extension=[/cyan] in the emulator's section of [cyan]Global Emulators.ini[/cyan] "
            "(or the wheel's Emulators.ini). Otherwise convert the ROMs."
        )


_MAME_INPUTS_FIELDS = ["mame", "game", "description", "wheels", "player", "control", "class",
                       "type", "kind", "analog", "standard", "increment", "decrement", "problem"]


def _mame_inputs_game(exe, name, on, result, panel, show_controls, rows) -> tuple[bool, bool]:
    """Print one game's findings and add its CSV rows; ``(off the panel, shared key)``."""
    from .mame_inputs import check_controls, checked_controls, key_name, keys_text, sorted_controls
    from .mame_inputs import panel_player, player_control

    dump = result.dump
    title = name + (f" - {dump.description}" if dump and dump.description else "")
    title += f" ({', '.join(on)})" if on else ""
    base = {"mame": str(exe), "game": name, "wheels": "; ".join(on),
            "description": dump.description if dump else ""}
    found = check_controls(name, dump.controls, panel, dump.description)
    checked = checked_controls(found.controls)
    notes: dict[int, list[str]] = {}
    for o in found.off_panel:
        notes.setdefault(id(o.control), []).append(
            f"off the panel: {' '.join(key_name(k) for k in o.keys)}")
    for s in found.shared:
        for c in s.controls:
            others = " and ".join(x.name for x in s.controls if x is not c)
            notes.setdefault(id(c), []).append(
                f"{' '.join(key_name(k) for k in s.keys)} also presses {others}")
    for c in found.device_only:
        notes.setdefault(id(c), []).append("only a joystick, mouse or gun")
    for c in found.unbound:
        notes.setdefault(id(c), []).append("no key")

    if found.problems:
        console.print(f"  [yellow]![/yellow] {escape(title)}")
    else:
        good = "each on a key the panel sends, " if panel else ""
        console.print(f"  [green]✓[/green] {escape(title)}: {len(checked)} control(s), "
                      f"{good}no key on two")
    for o in found.off_panel:
        how = f" ({o.seq_type})" if o.control.analog else ""
        console.print(f"      [yellow]off the panel:[/yellow] {escape(o.control.name)}{how} on "
                      f"{escape(', '.join(key_name(k) for k in o.keys))}")
    for s in found.shared:
        console.print(f"      [yellow]one key, two controls:[/yellow] "
                      f"{escape(', '.join(key_name(k) for k in s.keys))}: "
                      f"{escape(' and '.join(c.name for c in s.controls))}")
    extra = []
    if found.device_only:
        extra.append(f"{len(found.device_only)} only on a joystick, mouse or gun")
    if found.unbound:
        extra.append(f"{len(found.unbound)} with no key")
    if found.other_players and panel is not None:
        extra.append(f"{found.other_players} of players beyond {panel.players}, not counted")
    if extra:
        console.print(f"      [dim]{escape('; '.join(extra))}[/dim]")
    for c in sorted_controls(checked):
        if show_controls:
            console.print(f"      [dim]{escape(c.name)}:[/dim] {escape(keys_text(c))}")
        if panel is not None and player_control(c) and panel_player(c) > panel.players:
            notes.setdefault(id(c), []).append(f"player {panel_player(c)}: not on the panel")
        rows.append(dict(base, player=c.player, control=c.name, type=c.type, kind=c.kind,
                         analog="yes" if c.analog else "",
                         standard=c.seqs.get("standard", ""),
                         increment=c.seqs.get("increment", "") if c.analog else "",
                         decrement=c.seqs.get("decrement", "") if c.analog else "",
                         problem="; ".join(notes.get(id(c), [])), **{"class": c.cls}))
    return bool(found.off_panel), bool(found.shared)


@cli.command("mame-inputs")
@click.argument("games", nargs=-1)
@click.option("--wheel", "-w", "wheels", multiple=True,
              help="Every MAME game on this wheel (repeatable); with GAMES, only those of them.")
@click.option("--mame", "mame_exe", type=click.Path(dir_okay=False), default=None,
              help="Run this MAME program instead of the one RocketLauncher starts the games with.")
@click.option("--rompath", "rompaths", multiple=True,
              help="Another folder MAME looks for the ROMs in (repeatable).")
@click.option("--panel-keys", default=None,
              help='Keys the panel sends, e.g. "A,B,C,UP,DOWN" (default: LEDBlinky\'s input map '
                   "plus the sticks' keys in that MAME's default.cfg).")
@click.option("--players", type=click.IntRange(1, 8), default=None,
              help="Players on the panel (default: as many as LEDBlinky's input map names, else 2).")
@click.option("--controls", "show_controls", is_flag=True,
              help="Also list every control of each game with its keys.")
@click.option("--timeout", type=click.FloatRange(5, 600), default=60.0, show_default=True,
              help="Seconds to wait for one game before stopping MAME.")
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write every control, its keys and what was found to this CSV file.")
@click.option("--work-dir", type=click.Path(file_okay=False), default=None,
              help="Make the temporary working folder in here (default: the system's temp "
                   "folder; never inside MAME's folder).")
@click.option("--keep-work-dir", is_flag=True,
              help="Keep the working folder (MAME's lists and the cfgs it saved) afterward.")
def mame_inputs_cmd(games, wheels, mame_exe, rompaths, panel_keys, players, show_controls,
                    timeout, report_csv, work_dir, keep_work_dir):
    """List MAME games' real controls and keys by running MAME with no window; flag keys the panel can't send and keys two controls share.

    \b
    MAME's files can't say which keys a game uses: -listxml has no keys,
    a game's cfg names only what differs from the default, and a driver can
    give a control a key of its own (Z, Space, Shift, Alt) that no cfg
    names and default.cfg can't move.  So this starts MAME itself, one game
    at a time, with no window or sound and a small Lua plugin that writes
    every control with the keys MAME really uses (after default.cfg, the
    ctrlr file and the game's own cfg), then quits.

    \b
    Two checks:
      - off the panel: a control whose keys are none the panel sends
        (players beyond the panel's, and the operator's Service, Test and
        Tilt inputs, aren't counted)
      - one key, two controls: one key alone presses two different
        controls of the game, so one press does both

    \b
    The panel's keys come from LEDBlinky's LEDBlinkyInputMap.xml (its
    buttons) plus the sticks' keys in that MAME folder's default.cfg (or
    MAME's own), or from --panel-keys.  Without either, only shared keys
    are checked.

    \b
    A wheel that RocketLauncher's MAME module gives its own -cfg_directory
    or -ctrlr (StaticParameters / Parameters under [<wheel>] in its
    settings) runs with those, as RocketLauncher starts it.

    \b
    Read-only for the cabinet: MAME runs with -noreadconfig in a new
    temporary folder, with copies of default.cfg and the game's cfg, and
    every folder MAME writes points there; it is deleted afterward.
    Nothing is written to MAME's folder.  While it runs, RocketLauncher
    can't start that MAME, and a MAME already running stops it.

    \b
    Examples:
      spindoctor mame-inputs toutrun hcrash
      spindoctor mame-inputs --wheel "Driving Games" --report keys.csv
      spindoctor mame-inputs --mame "D:\\Arcade\\Emulators\\MAME\\mame64.exe" toutrun --controls
    """
    from .mame_inputs import MameBusy, MameGroup, MameRunner, parse_panel_keys, panel_from_input_map
    from .mame_inputs import valid_set_name, wheel_groups

    bad = [g for g in games if not valid_set_name(g)]
    if bad:
        raise click.UsageError(f"not a MAME set name: {', '.join(bad)} "
                               "(use the short name MAME and the wheel use, e.g. toutrun)")
    if not games and not wheels:
        raise click.UsageError("name one or more games, or a wheel with --wheel")
    if mame_exe and not Path(mame_exe).is_file():
        raise click.BadParameter(f"{mame_exe} not found", param_hint="--mame")
    panel_override = None
    if panel_keys:
        try:
            panel_override = parse_panel_keys(panel_keys, players or 0)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--panel-keys")

    config = _cfg()
    groups: list = []
    if wheels or not mame_exe:
        _check_config(config)
        if not config.rocketlauncher_dir:
            err_console.print("[red]rocketlauncher_dir isn't set[/red]: SpinDoctor needs it to know "
                              "which MAME starts each game (or name the program with --mame).")
            sys.exit(1)
        groups = wheel_groups(config, list(wheels) or None)
        if games:
            wanted = {g.lower() for g in games}
            for g in groups:
                g.games = {k: v for k, v in g.games.items() if k in wanted}
            groups = [g for g in groups if g.games]
            seen = {k for g in groups for k in g.games}
            missing = [g for g in games if g.lower() not in seen]
            if missing and not mame_exe:
                console.print(f"[yellow]Not on a visible wheel that starts it with MAME:[/yellow] "
                              f"{escape(', '.join(missing))} (name the program with --mame)")
        if wheels and not groups:
            console.print(f"[yellow]No MAME games on {escape(', '.join(wheels))}[/yellow] "
                          "(hidden wheels and MESS console wheels are left out).")
            return
    if mame_exe:
        own = {g.params for g in groups}
        merged = MameGroup(exe=Path(mame_exe), emulators=[Path(mame_exe).name],
                           params=own.pop() if len(own) == 1 else "")
        for g in groups:
            for k, value in g.games.items():
                merged.games.setdefault(k, value)
            merged.rompaths += [p for p in g.rompaths if p not in merged.rompaths]
        if not wheels:
            for name in games:
                merged.games.setdefault(name.lower(), (name, []))
        groups = [merged] if merged.games else []
    if not groups:
        console.print("[yellow]Nothing to run.[/yellow]")
        return

    rows: list[dict] = []
    read = off = shared = failed = 0
    panel_known = False
    console.print("[dim]MAME runs with no window, one game at a time; RocketLauncher can't start "
                  "that MAME until this is done.[/dim]")
    for group in groups:
        exe = group.exe
        names = sorted(group.games.values(), key=lambda v: v[0].lower())
        console.print(Panel(f" {escape(str(exe))} ({escape(', '.join(group.emulators))}) ",
                            style="bold blue"))
        if group.params:
            console.print(f"  [dim]The wheels' own MAME options (RocketLauncher's MAME module): "
                          f"{escape(group.params)}[/dim]")
        if not exe.is_file():
            console.print(f"  [red]✗[/red] {escape(str(exe))} not found: {len(names)} game(s) not read")
            failed += len(names)
            continue
        panel = panel_override or panel_from_input_map(config.ledblinky_dir, exe.parent, exe.name,
                                                       players or 0, group.params)
        if panel is not None:
            panel_known = True
            console.print(f"  [dim]Panel keys: {escape(panel.source)}[/dim]")
        else:
            console.print("  [yellow]No LEDBlinkyInputMap.xml and no --panel-keys[/yellow]: "
                          "only keys two controls share are checked.")
        try:
            with MameRunner(exe, list(rompaths) + group.rompaths,
                            Path(work_dir) if work_dir else None, timeout, keep_work_dir,
                            params=group.params) as runner:
                if keep_work_dir:
                    console.print(f"  [dim]Working folder: {escape(str(runner.work))}[/dim]")
                for name, on in names:
                    result = runner.run(name)
                    if result.state != "ok":
                        dump = result.dump
                        why = result.state + (f": {dump.error}" if dump and dump.error else "")
                        title = name + (f" ({', '.join(on)})" if on else "")
                        console.print(f"  [red]✗[/red] {escape(title)}: no list ({escape(why)})")
                        rows.append({"mame": str(exe), "game": name, "wheels": "; ".join(on),
                                     "problem": why})
                        failed += 1
                        continue
                    read += 1
                    game_off, game_shared = _mame_inputs_game(exe, name, on, result, panel,
                                                              show_controls, rows)
                    off += game_off
                    shared += game_shared
        except MameBusy as exc:
            err_console.print(f"[red]{escape(str(exc))}[/red]")
            sys.exit(1)
        except (OSError, ValueError) as exc:
            console.print(f"  [red]✗[/red] {escape(str(exc))}")
            failed += len(names)

    console.print()
    summary = f"{read} game(s) read"
    if panel_known:
        summary += f": {off} with a control on a key the panel doesn't send,"
    else:
        summary += " (panel keys unknown):"
    summary += f" {shared} with one key on two controls"
    if failed:
        summary += f"; {failed} not read"
    console.print(summary + ".")
    if off or shared:
        console.print("[dim]Fix: while the game runs, MAME's menu (Tab) > Input (this Machine); or, "
                      "with MAME closed, that control's <port> in the game's cfg. A key the driver "
                      "sets itself can only be moved per game, not in default.cfg.[/dim]")
    if report_csv:
        _write_dict_csv(Path(report_csv), _MAME_INPUTS_FIELDS, rows, extrasaction="ignore")
        console.print(f"Report: {escape(str(report_csv))}")


@cli.command("verify")
@_single_system_option("--system", "-s", required=True, help="System to verify.")
@click.option("--dat", "dat_path", type=click.Path(exists=True, dir_okay=False), required=True,
              help="No-Intro / Redump / TOSEC DAT XML file.")
@click.option("--show-good", is_flag=True,
              help="Also list verified-good ROMs (default: only problems).")
@click.option("--match", "match_mode",
              type=click.Choice(["inner", "wrapper", "auto"]), default="auto",
              show_default=True,
              help="How archives (zip/7z/rar/gz/chd) match the DAT. Most DATs "
                   "(No-Intro, Redump) catalog inner ROM hashes; TOSEC and some "
                   "older sets catalog wrapper bytes. `auto` (default) tries "
                   "inner first then wrapper; pass `inner` or `wrapper` to "
                   "force one.")
def verify_cmd(system, dat_path, show_good, match_mode):
    """Verify ROM file integrity against a No-Intro / Redump / TOSEC DAT.

    \b
    Each ROM is matched by SHA1, then CRC32, then size+name. Statuses:
      good     — exact match
      renamed  — hash matches but the filename differs from the DAT
      bad      — size matches a known entry but hashes don't, or an
                 archive holds a ROM whose hash isn't the DAT's
      unknown  — DAT doesn't list anything of this size

    Hashing is lazy: a file whose size is absent from the DAT skips
    hashing entirely so unknown homebrew won't slow the scan down.

    \b
    Most DATs (No-Intro, Redump) catalog inner ROM hashes; TOSEC and
    some older sets catalog wrapper bytes. `--match auto` (default)
    tries inner first then wrapper; pass `inner` or `wrapper` to force
    one.
    """
    from .verify import verify_system

    config = _checked_cfg()

    try:
        report = verify_system(
            system, Path(dat_path), Path(config.roms_dir), match_mode=match_mode,
        )
    except ValueError as e:
        err_console.print(f"[red]Can't verify:[/red] {escape(str(e))}")
        sys.exit(1)

    console.print(Panel(f" verify: {system} ", style="bold blue"))
    if not report.entries:
        console.print(f"[yellow]No files to verify under {Path(config.roms_dir) / system}[/yellow]")
        return

    style = {
        "good": "green",
        "renamed": "yellow",
        "bad": "red",
        "unknown": "dim",
    }
    tbl = Table(box=box.SIMPLE)
    tbl.add_column("Status", style="cyan", width=8)
    tbl.add_column("File", style="yellow")
    tbl.add_column("Detail")
    for e in report.entries:
        if e.status == "good" and not show_good:
            continue
        try:
            rel = e.path.relative_to(Path(config.roms_dir) / system)
        except ValueError:
            rel = e.path
        tbl.add_row(
            f"[{style.get(e.status, 'white')}]{e.status}[/{style.get(e.status, 'white')}]",
            str(rel),
            e.detail or (e.expected_name or ""),
        )
    console.print(tbl)
    summary = ", ".join(
        f"{k}: {v}" for k, v in sorted(report.summary.items())
    )
    console.print(f"\n[bold]Summary:[/bold] {summary}")


@cli.command("stats")
@_single_system_option("--system", "-s", default=None)
@click.option("--all", "all_systems", is_flag=True, default=True,
              help="Aggregate across all systems (default).")
def stats_cmd(system, all_systems):
    """Coverage dashboard: % of games with metadata + media per system.

    \b
    Reuses the audit pipeline so figures match what `spindoctor audit`
    reports. Useful for spotting which systems still need attention.
    """
    from .stats import collect_stats, top_missing_media

    config = _checked_cfg()
    if system:
        systems = [system]
    else:
        systems = _resolve_systems(config, None, True)

    report = collect_stats(systems, config)
    if not report.per_system:
        console.print("[yellow]No systems found.[/yellow]")
        return

    tbl = Table(title="Coverage by system", box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("ROMs", justify="right")
    tbl.add_column("DB", justify="right")
    tbl.add_column("Matched", justify="right")
    tbl.add_column("Metadata", justify="right")
    tbl.add_column("Media", justify="right")
    for s in report.per_system:
        tbl.add_row(
            s.system,
            str(s.total_roms),
            str(s.total_db_entries),
            f"{s.rom_coverage:.0%}",
            f"{s.metadata_coverage:.0%}",
            f"{s.media_coverage:.0%}",
        )
    console.print(tbl)

    grand = (
        f"\n[bold]Totals:[/bold] {report.total_roms} ROMs · "
        f"{report.total_db_entries} DB entries across "
        f"{len(report.per_system)} system(s)"
    )
    console.print(grand)

    missing = top_missing_media(report)
    if missing:
        console.print("\n[bold]Top missing media types[/bold]")
        for media_type, count in missing:
            console.print(f"  · [cyan]{media_type}[/cyan] — {count} game(s)")


# ─── fav / recent / tools ─────────────────────────────────────────────────────

@cli.group("fav")
def fav_group():
    """Manage favorites: each wheel's own list and the cross-system Favorites wheel.

    \b
    'fav add' puts a game on its own wheel's HyperSpin favorites list
    (Databases/<System>/favorites.txt, the Favorites button inside that
    wheel) unless --wheel says otherwise.
    The Favorites system is a synthetic HyperSpin system whose database
    is regenerated from ~/.spindoctor/favorites.json. Each entry there is
    a (source_system, rom_name) pair. After 'fav rebuild' you'll see one
    unified wheel inside HyperSpin containing favorites picked from any
    number of source systems, including every wheel's own favorites.
    """


_FAV_WHEEL_CHOICES = click.Choice(["own", "favorites", "both"])


def _print_fav_change(change, removing: bool) -> None:
    from .favorites import change_lines
    styles = {"+": "[green]+[/green]", "-": "[green]-[/green]", "=": "[yellow]=[/yellow]"}
    for kind, text in change_lines(change, removing=removing):
        if kind == "note":
            console.print(f"[dim]  note: {escape(text)}[/dim]")
        else:
            console.print(f"{styles[kind]} {escape(text)}")


@fav_group.command("add")
@click.argument("system_name")
@click.argument("rom_name")
@click.option("--wheel", type=_FAV_WHEEL_CHOICES, default="own", show_default=True,
              help="own: the game's own wheel (its HyperSpin favorites list, "
                   "Databases/<System>/favorites.txt); favorites: the "
                   "cross-system Favorites wheel only; both.")
@click.option("--display-name", default=None,
              help="Override the Favorites wheel display name (default: the "
                   "game's description with --wheel both, else ROM name).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Save the favorite (default: preview what would change).")
def fav_add(system_name, rom_name, wheel, display_name, apply_changes):
    """Add a favorite to the game's own wheel, the Favorites wheel or both.

    Previews by default; pass --apply to save it.
    """
    from .favorites import WheelFavoritesError, add_favorite, load_store, save_store
    config = _cfg()
    store = load_store()
    _print_dry_run(apply_changes, "No favorites will be saved.")
    try:
        change = add_favorite(store, config, system_name, rom_name,
                              wheel=wheel, display_name=display_name,
                              dry_run=not apply_changes)
    except WheelFavoritesError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
        sys.exit(1)
    if change.store_changed and apply_changes:
        save_store(store, tmp_dir=config.effective_atomic_tmp_dir)
    _print_fav_change(change, removing=False)


@fav_group.command("remove")
@click.argument("system_name")
@click.argument("rom_name")
@click.option("--wheel", type=_FAV_WHEEL_CHOICES, default="both", show_default=True,
              help="own: the game's own wheel's favorites list; favorites: the "
                   "Favorites wheel only (a game still on its wheel's list comes "
                   "back at the next rebuild); both.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Remove the favorite (default: preview what would change).")
def fav_remove(system_name, rom_name, wheel, apply_changes):
    """Remove a favorite from the game's own wheel and the Favorites wheel.

    Previews by default; pass --apply to remove it.
    """
    from .favorites import (
        FavoriteEntry, WheelFavoritesError, _resolve_target_names, load_store,
        remove_favorite, save_store,
    )
    from .medialink import remove_target
    config = _cfg()
    store = load_store()
    _print_dry_run(apply_changes, "No favorites will be removed.")
    try:
        change = remove_favorite(store, config, system_name, rom_name, wheel=wheel,
                                 dry_run=not apply_changes)
    except WheelFavoritesError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
        sys.exit(1)
    if change.store_changed and apply_changes:
        save_store(store, tmp_dir=config.effective_atomic_tmp_dir)
        # Drop mirrored media for the removed game so we don't leave orphans
        # behind until the next rebuild — matches the standalone
        # `spindoctor-fav remove` behavior.
        if config.hyperspin_dir:
            name = change.rom_name
            target_names = _resolve_target_names(store.entries + [
                FavoriteEntry(system_name, name, name, "")
            ])
            stale = target_names.get(f"{system_name}::{name}")
            if stale:
                remove_target(config.media_dir, store.target_system, stale)
    _print_fav_change(change, removing=True)


@fav_group.command("list")
@click.option("--json", "as_json", is_flag=True,
              help="Print JSON: each favorite with whether HyperSpin marks it, and whether it is on "
                   "the Favorites wheel, after a look through every wheel's own list.")
def fav_list(as_json):
    """List every entry in the favorites store."""
    from .favorites import favorite_rows, gone_favorites, load_store
    config = _cfg()
    store = load_store()
    if as_json:
        rows, result = favorite_rows(store, config)
        click.echo(json.dumps({
            "wheel": store.target_system,
            "favorites": [row._asdict() for row in rows],
            "notes": result.warnings + result.kept,
        }, indent=2))
        return
    if not store.entries:
        console.print("[dim]No favorites set.[/dim]")
        return
    tbl = Table(title=f"Favorites → '{store.target_system}'", box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("ROM", style="yellow")
    tbl.add_column("Display name")
    tbl.add_column("Added", style="dim")
    gone = gone_favorites(store.entries, config)
    if gone:
        tbl.add_column("On the wheel")
    for e in store.entries:
        tbl.add_row(e.system, e.rom_name, e.display_name, e.added,
                    *(["[yellow]no, the game is gone[/yellow]" if e in gone else "yes"] if gone else []))
    console.print(tbl)


def _run_native_sync(store, config, verbose: bool, apply_changes: bool, src_cache=None):
    """Run favorites.sync_native with a live per-console counter, save what it
    changed with *apply_changes*, and print it.

    In a terminal, renders an in-place ``Scanning <System> (i/N)…`` status
    line while the crawl runs.  When stdout is a pipe (e.g. the GUI capturing
    output, or redirection), the live status is skipped entirely — Rich's
    Live display emits cursor-control codes and carriage-return updates that
    can leave the GUI's line-buffered reader waiting on a newline that never
    arrives, the same pipe hazard ``_make_progress`` guards against.  With
    *verbose*, per-console detail lines (newline-terminated, pipe-safe) are
    printed regardless.
    """
    from .favorites import save_synced, sync_lines, sync_native

    def log_cb(msg: str) -> None:
        console.print(f"[dim]{escape(msg)}[/dim]")

    log = log_cb if verbose else None

    if not sys.stdout.isatty():
        # Pipe / redirect: no live status, just the (optional) verbose lines.
        result = sync_native(store, config, log_cb=log, verbose=verbose, src_cache=src_cache)
    else:
        with console.status("[cyan]Scanning consoles for favorites…[/cyan]") as status:
            def progress_cb(index: int, total: int, system: str) -> None:
                status.update(
                    f"[cyan]Scanning[/cyan] {escape(system)} [dim]({index}/{total})[/dim]…"
                )
            result = sync_native(
                store, config,
                progress_cb=progress_cb,
                log_cb=log,
                verbose=verbose,
                src_cache=src_cache,
            )
    saved: list[str] = []
    if apply_changes:
        result, saved = save_synced(store, config, result)
    for w in result.warnings:
        console.print(f"[yellow]WARNING:[/yellow] {escape(w)}")
    styles = {"+": "[green]+[/green]", "-": "[yellow]-[/yellow]"}
    for kind, text in sync_lines(result, applied=apply_changes):
        if kind == "note":
            console.print(f"[yellow]  note: {escape(text)}[/yellow]", highlight=False)
        else:
            console.print(f"  {styles[kind]} {escape(text)}", highlight=False)
    for line in saved:
        console.print(f"[dim]  note: {escape(line)}[/dim]", highlight=False)
    if result.added:
        console.print(f"[green]+[/green] {'synced' if apply_changes else 'would sync'} {result.added} new "
                      "favorite(s) from HyperSpin per-system lists.")
    elif not result.marked:
        console.print(
            "[dim]sync: 0 favorites found in HyperSpin per-system lists — "
            "add favorites with the F key in HyperSpin or use[/dim] "
            "[cyan]spindoctor fav add[/cyan]"
        )
    else:
        console.print("[dim]sync: no new favorites in HyperSpin per-system lists.[/dim]")
    for note in result.notes:
        console.print(f"[dim]  note: {escape(note)}[/dim]")
    return result


@fav_group.command("sync")
@click.option("--verbose", "-v", is_flag=True,
              help="Show each console as it is scanned.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Save the favorites (default: preview what would change).")
def fav_sync(verbose, apply_changes):
    """Bring your favorites in line with the ones marked in HyperSpin.

    HyperSpin's built-in F-key writes per-system Favorites lists. This
    command adds them to your cross-system favorites so you can use
    either workflow, and takes off the ones that came from there and that
    HyperSpin no longer marks. Favorites added only to the Favorites wheel
    stay, and so does everything whose list or database is missing, empty,
    or unreadable. The list is copied before anything leaves it.
    Previews by default; pass --apply to save.
    """
    from .favorites import load_store
    config = _checked_cfg()
    store = load_store()
    _print_dry_run(apply_changes, "No favorites will be saved.")
    _run_native_sync(store, config, verbose, apply_changes)


@fav_group.command("rebuild")
@click.option("--media-mode",
              type=click.Choice(["link", "symlink", "copy", "auto", "none"]),
              default="auto",
              help="How to mirror media into the Favorites system.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the rebuild (default: dry-run preview).")
@click.option("--verbose", "-v", is_flag=True,
              help="Show each console scanned during sync and each media file mirrored.")
def fav_rebuild(media_mode, apply_changes, verbose):
    """Regenerate the Favorites HyperSpin system + media + launchers.

    \b
    Idempotent — safe to run on every boot. Steps:
      0. Add the favorites marked in HyperSpin, and take off the ones
         that came from there and are no longer marked (see 'fav sync')
      1. Write Databases/<Favorites>/<Favorites>.xml from favorites.json
      2. Mirror media (hardlinks by default; falls back to copy)
      3. Write per-game PCLauncher INIs that route via RocketLauncher

    A favorite whose game is gone from its system's database stays in the
    list, but off the wheel until the game is back.
    """
    from .favorites import gone_lines, load_store, rebuild
    from .medialink import LinkMode
    config = _checked_cfg()
    _warn_rocketlauncher_dir(config)
    # Print the dry-run banner up front so it isn't buried under the sync
    # step's output.
    _print_dry_run(apply_changes)
    store = load_store()
    src_cache: dict = {}
    _run_native_sync(store, config, verbose, apply_changes, src_cache)
    skip_media = media_mode == "none"
    mode = LinkMode.AUTO if skip_media else LinkMode(media_mode)
    summary = rebuild(store, config, media_mode=mode, skip_media=skip_media,
                      dry_run=not apply_changes, verbose=verbose, src_cache=src_cache)
    for line in gone_lines(summary.gone, applied=apply_changes):
        console.print(f"[yellow]  note: {escape(line)}[/yellow]", highlight=False)
    _print_synth_summary("Favorites", summary)
    if apply_changes:
        _sync_ledblinky_collection(config, store.target_system, apply_changes)
    if summary.media_errors:
        sys.exit(1)


@fav_group.command("clear")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually clear (default: dry-run preview).")
def fav_clear(apply_changes):
    """Empty the favorites store and remove the synthetic Favorites wheel.

    \b
    Dry-run by default — prints what would be removed without touching disk.
    Pass --apply to commit the deletion.

    \b
    Removes:
      * All entries from ~/.spindoctor/favorites.json
      * Databases/<Favorites>/<Favorites>.xml
      * All media files under Media/<Favorites>/
      * PCLauncher INIs under <RocketLauncher>/Modules/PCLauncher/<Favorites>/

    All of it is backed up first, for [cyan]scrub-restore[/cyan].
    RocketLauncher Statistics.ini files are never modified.
    """
    from .favorites import clear_favorites, load_store
    config = _cfg()
    store = load_store()
    _print_dry_run(apply_changes, "No changes will be made.")
    _back_up_before_clearing(config, store.target_system, apply_changes, favorites=True)
    result = clear_favorites(store, config, dry_run=not apply_changes)
    verb = "Would remove" if not apply_changes else "Removed"
    target_system = store.target_system
    n = result.entries_cleared
    # Print the store row first, then delegate wheel details to the shared helper.
    console.print(
        f"{verb} {n} entr{'y' if n == 1 else 'ies'} from store "
        f"([dim]{result.store_path}[/dim])"
    )
    if result.wheel is not None:
        _print_clear_wheel_summary(target_system, result.wheel, apply_changes)


@cli.group("recent")
def recent_group():
    """Manage the Recently Played wheel (auto-derived from RocketLauncher stats)."""


@recent_group.command("rebuild")
@click.option("--limit", type=int, default=20,
              help="Number of recent games to keep (default 20).")
@click.option("--target-system", default="Recently Played",
              help="Synthetic system name (default 'Recently Played').")
@click.option("--media-mode",
              type=click.Choice(["link", "symlink", "copy", "auto", "none"]),
              default="auto")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the rebuild (default: dry-run preview).")
@click.option("--verbose", "-v", is_flag=True,
              help="Show each media file mirrored.")
def recent_rebuild(limit, target_system, media_mode, apply_changes, verbose):
    """Rebuild the Recently Played system from RocketLauncher Statistics.ini files.

    \b
    Reads RocketLauncher's launch stats (no extra hooks required), keeps
    the most-recent N games across every system, and regenerates the
    HyperSpin system + media mirrors + per-game launchers.
    """
    from .medialink import LinkMode
    from .recent import rebuild
    config = _checked_cfg()
    _warn_rocketlauncher_dir(config)
    skip_media = media_mode == "none"
    mode = LinkMode.AUTO if skip_media else LinkMode(media_mode)
    _print_dry_run(apply_changes)
    from ._testrun import ActiveRunError
    try:
        summary = rebuild(
            config,
            target_system=target_system,
            limit=limit,
            media_mode=mode,
            skip_media=skip_media,
            dry_run=not apply_changes,
            verbose=verbose,
        )
    except ActiveRunError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    _print_synth_summary("Recently Played", summary)
    if apply_changes:
        _sync_ledblinky_collection(config, target_system, apply_changes)
    if summary.media_errors:
        sys.exit(1)


@recent_group.command("list")
@click.option("--limit", type=int, default=20)
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
def recent_list(limit, as_json):
    """Print the top-N games by last-played timestamp.

    The × column is real plays, as in stats-report: RocketLauncher saves
    its play count two low, so 2 is added to counts from Data/Statistics.
    """
    from .recent import collect_play_records, top_recent
    config = _cfg()
    read_warnings: list[str] = []
    records = top_recent(collect_play_records(config, warnings=read_warnings), limit=limit)
    if as_json:
        click.echo(json.dumps({"games": [
            {"system": r.system, "rom_name": r.rom_name, "last_played": r.isoformat(), "plays": r.play_count}
            for r in records
        ], "warnings": read_warnings}, indent=2))
        return
    for w in read_warnings:
        console.print(f"[yellow]WARNING:[/yellow] {escape(w)}")
    if not records:
        if not config.rocketlauncher_dir:
            console.print(
                "[dim]No play records found.[/dim] "
                "[yellow]rocketlauncher_dir is not configured[/yellow] — "
                "set it in the Setup tab or run: "
                "[cyan]spindoctor config set rocketlauncher_dir <path>[/cyan]"
            )
        elif not Path(config.rocketlauncher_dir).exists():
            console.print(
                f"[dim]No play records found.[/dim] "
                f"[yellow]rocketlauncher_dir [cyan]{config.rocketlauncher_dir}[/cyan] "
                "does not exist on disk.[/yellow]"
            )
        else:
            rl_stats = Path(config.rocketlauncher_dir) / "Settings"
            console.print(
                f"[dim]No play records found.[/dim] "
                f"RocketLauncher statistics are read from [cyan]{rl_stats}[/cyan] — "
                "launch some games in HyperSpin first to populate them."
            )
        return
    tbl = Table(title=f"Top {len(records)} recently played", box=box.ROUNDED)
    tbl.add_column("Last played", style="cyan")
    tbl.add_column("System")
    tbl.add_column("ROM", style="yellow")
    tbl.add_column("×", justify="right")
    for r in records:
        tbl.add_row(
            r.last_played.strftime("%Y-%m-%d %H:%M"),
            r.system, escape(r.rom_name), str(r.play_count),
        )
    console.print(tbl)


@recent_group.command("clear")
@click.option("--target-system", default="Recently Played",
              help="Synthetic system name to clear (default 'Recently Played').")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually delete files (default: dry-run preview).")
def recent_clear(target_system, apply_changes):
    """Remove the synthetic Recently Played wheel from disk.

    \b
    Dry-run by default — prints what would be removed without touching disk.
    Pass --apply to commit the deletion.

    \b
    Removes:
      * Databases/<Recently Played>/<Recently Played>.xml
      * All media files under Media/<Recently Played>/
      * PCLauncher INIs under <RocketLauncher>/Modules/PCLauncher/<Recently Played>/

    All of it is backed up first, for [cyan]scrub-restore[/cyan].
    RocketLauncher Statistics.ini files are never modified — the wheel
    can be rebuilt at any time with [cyan]recent rebuild --apply[/cyan].
    """
    _clear_synthetic_wheel(target_system, apply_changes)


def _print_clear_wheel_summary(target_system: str, summary, apply_changes: bool,
                               stats_kept: bool = True) -> None:
    """Print a Rich grid summarizing a clear-wheel operation."""
    verb = "Would remove" if not apply_changes else "Removed"
    grid = Table.grid(padding=(0, 2))
    grid.add_row("[bold]Clear wheel:[/bold]", f"[cyan]{target_system}[/cyan]")
    if summary.db_removed:
        grid.add_row(
            f"[cyan]{verb}:[/cyan]",
            f"Databases/{target_system}/{target_system}.xml",
        )
    else:
        grid.add_row("[cyan]Database:[/cyan]", "[dim]not found (nothing to remove)[/dim]")
    grid.add_row(
        f"[cyan]{verb}:[/cyan]",
        f"{summary.media_files_removed} media file(s) under Media/{target_system}/",
    )
    grid.add_row(
        f"[cyan]{verb}:[/cyan]",
        f"{summary.ini_files_removed} PCLauncher INI(s)",
    )
    if stats_kept:
        grid.add_row(
            "[cyan]Note:[/cyan]",
            "RocketLauncher Statistics.ini files are not modified.",
        )
    console.print(grid)
    for e in summary.errors:
        console.print(f"[red]ERROR:[/red] {e}")
        _mark_failed()


def _warn_rocketlauncher_dir(config) -> None:
    """Emit a console warning if rocketlauncher_dir is missing or invalid."""
    if not config.rocketlauncher_dir:
        console.print(
            "[yellow]WARNING:[/yellow] rocketlauncher_dir is not configured — "
            "no system INI or PCLauncher INIs will be written. "
            "Set it in the Setup tab or run: "
            "[cyan]spindoctor config set rocketlauncher_dir <path>[/cyan]"
        )
    elif not Path(config.rocketlauncher_dir).exists():
        console.print(
            f"[yellow]WARNING:[/yellow] rocketlauncher_dir "
            f"[cyan]{config.rocketlauncher_dir}[/cyan] is configured but does "
            "not exist on disk — no system INI or PCLauncher INIs will be written."
        )


_ASSET_LABELS: dict[str, str] = {
    "wheel_art":      "Wheel art",
    "background":     "Background",
    "music":          "Music",
    "video":          "Video",
    "theme":          "Theme zip",
    "navigate_sound": "Wheel Click sound",
}


def _add_bundled_asset_rows(
    grid,
    bundled: dict,
    skip_no_asset: bool = True,
) -> None:
    """Append bundled-asset status rows to *grid*.

    *bundled* maps asset key → ``(path, status)`` as returned by
    :func:`~spindoctor.rocketlauncher.install_bundled_system_assets`.

    *skip_no_asset* (default ``True``) suppresses rows where status is
    ``"no_asset"`` — keeps output clean for non-synthetic wheels.
    """
    for asset_key in ("wheel_art", "background", "music", "video", "theme", "navigate_sound"):
        pair = bundled.get(asset_key)
        if pair is None:
            continue
        path, status = pair
        if status == "no_asset" and skip_no_asset:
            continue
        asset_label = _ASSET_LABELS[asset_key]
        if status == "installed":
            val = f"[green]installed[/green] → {path}"
        elif status == "dry_run":
            val = f"[yellow]would install[/yellow] → {path}"
        elif status == "skipped":
            val = f"[dim]skipped (already exists)[/dim] → {path}"
        else:
            val = "[dim]no bundled asset[/dim]"
        grid.add_row(f"[cyan]{asset_label}:[/cyan]", val)


def _print_synth_summary(label: str, summary, ini_skip_reason: Optional[str] = None) -> None:
    grid = Table.grid(padding=(0, 2))
    grid.add_row(f"[bold]{label} system:[/bold]", str(summary.target_system))
    grid.add_row("[cyan]Entries:[/cyan]", str(summary.entries))
    grid.add_row("[cyan]Pruned:[/cyan]", str(summary.pruned))
    grid.add_row("[cyan]Database:[/cyan]", str(summary.db_path or "[dim]<not written>[/dim]"))
    grid.add_row(
        "[cyan]Media:[/cyan]",
        f"linked={summary.media_linked} "
        f"copied={summary.media_copied} "
        f"skipped={summary.media_skipped}",
    )
    grid.add_row("[cyan]Launchers:[/cyan]", str(summary.inis_written))
    ini_path = getattr(summary, "system_ini_path", None)
    reason = ini_skip_reason or "rocketlauncher_dir not set or invalid"
    grid.add_row(
        "[cyan]System INI:[/cyan]",
        str(ini_path) if ini_path else f"[yellow]skipped ({reason})[/yellow]",
    )
    bundled = getattr(summary, "bundled_assets", {}) or {}
    _add_bundled_asset_rows(grid, bundled)
    console.print(grid)
    read_warnings = getattr(summary, "read_warnings", None) or []
    for w in read_warnings:
        console.print(f"[yellow]WARNING:[/yellow] {escape(w)}")
    if summary.media_errors:
        console.print(f"[red]{len(summary.media_errors)} media error(s):[/red]")
        for e in summary.media_errors[:5]:
            console.print(f"  [red]·[/red] {e}")


@cli.group("introvideo")
def introvideo_group():
    """Manage the pool of intro videos HyperSpin plays on boot.

    \b
    The pool folder (intro_randomizer_dir) IS the database: every video
    file directly inside it is enabled (in rotation). 'remove' moves a
    video into a Disabled\\ subfolder — nothing is ever deleted — and
    'restore' moves it back. 'swap' does a live scan + a fresh random pick
    + a copy over intro_video_target every time it runs, so there's no
    persisted order to keep in sync or shuffle.

    \b
    'install-autorun' / 'uninstall-autorun' register (or remove) a Windows
    Task Scheduler logon task that runs 'swap --apply' automatically —
    no dependency on HyperSpin, RocketLauncher, or HyperHQ.
    """


@introvideo_group.command("list")
def introvideo_list():
    """List every intro video — enabled (in rotation) or disabled — and whether HyperSpin can play it.

    \b
    HyperSpin plays an MP4 with H.264 video and AAC sound (or none), or an
    FLV, told by the file's bytes, not its name: 'swap' never picks any
    other. Also flags the intro in intro_video_target when HyperSpin can't
    play it, and says whether the auto-run logon task is on.
    """
    from .introvideo import (
        CONVERT_COMMAND, PLAYABLE, IntroVideoError, autorun_minutes, autorun_status, list_videos, target_problem,
    )
    from .scraper import _fmt_duration

    config = _cfg()
    try:
        videos = list_videos(config)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    if not videos:
        console.print(f"[dim]No intro videos found in {config.intro_randomizer_dir}[/dim]")
    else:
        tbl = Table(title=f"Intro videos — {config.intro_randomizer_dir}", box=box.ROUNDED)
        tbl.add_column("File", style="cyan")
        tbl.add_column("Status")
        tbl.add_column("Length", justify="right")
        tbl.add_column("Size", justify="right")
        tbl.add_column("Plays in HyperSpin")
        for v in videos:
            status = "[green]enabled[/green]" if v.enabled else "[dim]disabled[/dim]"
            if v.plays_next:
                status += ", [green]plays next[/green]"
            size = f"{v.size_bytes / 1_048_576:.1f} MB" if v.size_bytes else "-"
            plays = "[green]yes[/green]" if v.problem is None else f"[red]no[/red]: {escape(v.problem)}"
            length = _fmt_duration(v.seconds) if v.seconds is not None else "-"
            tbl.add_row(v.filename, status, length, size, plays)
        console.print(tbl)
        enabled_n = sum(1 for v in videos if v.enabled)
        console.print(f"\n[dim]{len(videos)} video(s) — {enabled_n} enabled (in rotation)[/dim]")
        bad = [v for v in videos if v.enabled and v.problem]
        if bad:
            them = "it" if len(bad) == 1 else "them"
            console.print(
                f"[yellow]{len(bad)} enabled video(s) HyperSpin can't play: swap never picks "
                f"{them}.[/yellow] It plays {PLAYABLE}. Convert {them} into MP4s it plays (an H.264 "
                f"picture is kept as it is, nothing lost): [cyan]{CONVERT_COMMAND}[/cyan]"
            )

    problem = target_problem(config) if config.intro_video_target else None
    if problem:
        console.print(
            f"[red]The intro HyperSpin plays now, {escape(config.intro_video_target)}, is {escape(problem)}: "
            f"HyperSpin can't play it, and may sit on a black screen until a key is pressed.[/red] "
            f"Put one it can play there: spindoctor introvideo swap --apply"
        )
    try:
        auto_run = autorun_status()
    except RuntimeError:        # not Windows, or Task Scheduler didn't answer
        return
    if auto_run.stale:
        console.print("[yellow]Auto-run is out of date[/yellow]: an older SpinDoctor set it up, or a file it runs is "
                      "gone. Fix it: [cyan]spindoctor introvideo install-autorun --apply[/cyan]")
    elif auto_run.registered:
        console.print(f"Auto-run is on: a random video after each login, {autorun_minutes():g} minute(s) after "
                      "HyperSpin's intro ends.")
    else:
        console.print("[dim]Auto-run is off. Turn it on: spindoctor introvideo install-autorun --apply[/dim]")


@introvideo_group.command("add")
@click.argument("sources", nargs=-1, required=True,
                 type=click.Path(exists=True, dir_okay=False))
@click.option("--apply", "apply_changes", is_flag=True,
              help="Copy the file(s) into the pool. Without this flag, "
                   "only a preview is printed.")
def introvideo_add(sources, apply_changes):
    """Add one or more videos to the intro pool."""
    from .introvideo import IntroVideoError, add_videos

    config = _cfg()
    try:
        results = add_videos(config, [Path(s) for s in sources], apply=apply_changes)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    for source, result in zip(sources, results):
        if result.in_disabled:
            console.print(f"[yellow]already in Disabled\\:[/yellow] {escape(str(result.dest))}. Restore it instead: "
                          f'spindoctor introvideo restore "{escape(result.dest.name)}" --apply')
            continue
        if result.already_present:
            console.print(f"[yellow]already in pool:[/yellow] {result.dest}")
            continue
        if not apply_changes:
            console.print(f"Would copy to [cyan]{result.dest}[/cyan]")
        else:
            console.print(f"[green]+[/green] {result.dest.name}")
        if result.dest.name != Path(source).name:
            console.print(f"  [dim]The pool or Disabled\\ has another video called "
                          f"{escape(Path(source).name)}.[/dim]")
        if result.problem:
            console.print(f"  [yellow]HyperSpin can't play it ({escape(result.problem)}): "
                          "swap won't pick it.[/yellow]")

    if any(r.problem and r.copied for r in results):
        from .introvideo import CONVERT_COMMAND, PLAYABLE

        console.print(f"[dim]HyperSpin plays {PLAYABLE}. Convert it into one: {CONVERT_COMMAND}[/dim]")
    if not apply_changes:
        console.print("[dim]Re-run with --apply to commit.[/dim]")


def _other_name(result) -> str:
    """The name a moved intro video got when its own was taken there, else ""."""
    return escape(result.new_name) if result.new_name.lower() != result.filename.lower() else ""


@introvideo_group.command("remove")
@click.argument("filenames", nargs=-1, required=True)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Move the file(s) into Disabled\\. Without this flag, "
                   "only a preview is printed. The video file itself is "
                   "never deleted.")
def introvideo_remove(filenames, apply_changes):
    """Take one or more videos out of rotation (moved to Disabled\\, never deleted)."""
    from .introvideo import IntroVideoError, remove_videos

    config = _cfg()
    try:
        results = remove_videos(config, list(filenames), apply=apply_changes)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    any_moved = False
    for result in results:
        if result.reason == "not_found":
            console.print(f"[yellow]not found (enabled):[/yellow] {result.filename}")
            continue
        any_moved = True
        verb = "Would move" if not apply_changes else "[green]-[/green] Moved"
        new_name = _other_name(result)
        console.print(f"{verb} [cyan]{result.filename}[/cyan] to Disabled\\"
                      + (f" as [cyan]{new_name}[/cyan]: it has another video called that" if new_name else ""))

    if not apply_changes and any_moved:
        console.print(
            "[dim]Re-run with --apply to commit. The video file is never "
            "deleted — 'introvideo restore' moves it back.[/dim]"
        )


@introvideo_group.command("restore")
@click.argument("filenames", nargs=-1, required=True)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Move the file(s) back into rotation. Without this "
                   "flag, only a preview is printed.")
def introvideo_restore(filenames, apply_changes):
    """Put one or more disabled videos back into rotation."""
    from .introvideo import IntroVideoError, restore_videos

    config = _cfg()
    try:
        results = restore_videos(config, list(filenames), apply=apply_changes)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    any_moved = False
    for result in results:
        if result.reason == "not_found":
            console.print(f"[yellow]not found (disabled):[/yellow] {result.filename}")
            continue
        any_moved = True
        verb = "Would restore" if not apply_changes else "[green]+[/green] Restored"
        new_name = _other_name(result)
        console.print(f"{verb} [cyan]{result.filename}[/cyan] to the pool"
                      + (f" as [cyan]{new_name}[/cyan]: it has another video called that" if new_name else ""))

    if not apply_changes and any_moved:
        console.print("[dim]Re-run with --apply to commit.[/dim]")


@introvideo_group.command("swap")
@click.argument("filename", required=False)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Copy the picked video over intro_video_target. Without "
                   "this flag, only a preview pick is printed.")
def introvideo_swap(filename, apply_changes):
    """Copy a random enabled video HyperSpin can play, or the one you name, over intro_video_target.

    \b
    An intro that is there now and isn't in the pool, such as the one
    HyperSpin came with, is first copied to the pool's Disabled\\ folder;
    'introvideo restore' puts it in rotation.

    \b
    A live scan + a fresh random pick every run — the same thing the
    Windows logon task (see 'install-autorun') runs automatically. Handy
    for testing the swap by hand without waiting for a reboot. Videos
    HyperSpin can't play (anything but an MP4 with H.264 video and AAC
    sound, or an FLV, told by the file's bytes) are skipped and named.

    \b
    Give the FILENAME of an enabled video ('introvideo list' shows them) to
    use that one instead of a random pick. It stays until the next swap, so
    with the logon task installed the next logon replaces it; run
    'introvideo uninstall-autorun --apply' to keep it.

    \b
    Examples:
      spindoctor introvideo swap --apply
      spindoctor introvideo swap "Capcom Intro.mp4" --apply
    """
    from .introvideo import IntroVideoError, autorun_on, swap_video

    def waiting(exc: OSError, seconds: float) -> None:
        console.print(
            f"[yellow]The intro can't be replaced yet[/yellow] ({escape(str(exc))}). HyperSpin may be "
            f"playing it: trying again for up to {max(1, round(seconds / 60))} minute(s). "
            "Stopping now leaves the intro as it is."
        )

    config = _cfg()
    try:
        result = swap_video(config, filename, apply=apply_changes, on_wait=waiting)
    except IntroVideoError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    for name, problem in result.skipped:
        console.print(f"[yellow]Skipped[/yellow] {escape(name)}: HyperSpin can't play it ({escape(problem)})")
    if result.picked is None:
        if result.skipped:
            console.print(f"[yellow]No video in the pool that HyperSpin can play — nothing "
                          f"swapped; {escape(result.target.name)} is left as it is.[/yellow] "
                          "Convert them into MP4s it plays: spindoctor introvideo convert --apply")
        else:
            console.print("[yellow]No videos in the pool — nothing to swap.[/yellow]")
        return

    if result.kept is not None:
        console.print(
            f"{'Would first copy' if not apply_changes else 'Copied'} the intro that "
            f"{'is' if not apply_changes else 'was'} there, which isn't in the pool, to "
            f"Disabled\\{escape(result.kept.name)}. 'introvideo restore' puts it in rotation."
        )
    verb = "Would copy" if not apply_changes else "[green]✓[/green] Copied"
    console.print(f"{verb} [cyan]{escape(result.picked)}[/cyan] → {escape(str(result.target))}")
    if filename is not None and autorun_on():
        console.print("[yellow]Auto-run is on, so the next login puts a random video in its place.[/yellow] "
                      "To keep this one, turn auto-run off: spindoctor introvideo uninstall-autorun --apply")
    if not apply_changes:
        console.print("[dim]Re-run with --apply to commit.[/dim]")


def _parse_max_size(value: Optional[str]) -> "Optional[tuple[int, int]]":
    """``--max-size`` WIDTHxHEIGHT, or None for 'keep'; exits on a bad value."""
    if value is None or value.strip().lower() == "keep":
        return None
    try:
        width, height = (int(n) for n in value.lower().replace(" ", "").split("x"))
    except ValueError:
        width = height = 0
    if width <= 0 or height <= 0:
        err_console.print(f"[red]--max-size takes WIDTHxHEIGHT (1920x1080) or keep, not {escape(value)}[/red]")
        sys.exit(2)
    return width, height


@introvideo_group.command("convert")
@click.argument("filenames", nargs=-1)
@click.option("--max-size", metavar="WIDTHxHEIGHT",
              help="Fit a re-encoded picture into this size, or 'keep' its size. Default: HyperSpin's "
                   "[Resolution] Width x Height, else 1920x1080. A picture is never enlarged.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Convert. Without this flag, only what would be done is printed.")
def introvideo_convert(filenames, max_size, apply_changes):
    """Convert intro videos HyperSpin can't play into MP4s it plays.

    \b
    HyperSpin plays an MP4 with H.264 video and AAC sound, or an FLV.
    Every enabled video it can't play (or each one named) becomes
    <name>.mp4 in the pool (<name>_2.mp4 when that is taken), with ffmpeg:
    - an H.264 picture (8-bit 4:2:0) is copied as it is, nothing lost;
    - any other (AV1, VP9, HEVC ...) is re-encoded to H.264 at a quality
      that looks the same (x264 CRF 16, preset slow), fitted into
      HyperSpin's screen (--max-size);
    - AAC sound is copied; any other becomes AAC at 256 kb/s.
    Cover art, subtitles and chapters are left out. The MP4 must read as
    one HyperSpin plays and be as long as the original, or nothing
    changes. The original moves to Disabled\\, never deleted: 'restore'
    puts it back.

    \b
    Examples:
      spindoctor introvideo convert
      spindoctor introvideo convert --apply
      spindoctor introvideo convert "Bad Apple.mkv" --max-size keep --apply
    """
    import time

    from .display_mode import hyperspin_resolution
    from .introvideo import (
        CONVERT_CRF,
        CONVERT_SOUND_KBPS,
        DEFAULT_MAX_SIZE,
        IntroVideoError,
        convert_video,
        plan_conversions,
        remove_leftovers,
        target_problem,
    )
    from ._runtime import asked_to_stop
    from .media import _find_ffmpeg

    config = _cfg()
    if max_size is None:
        box = hyperspin_resolution(config)
        where = "HyperSpin's screen" if box else "the default"
        box = box or DEFAULT_MAX_SIZE
    else:
        box = _parse_max_size(max_size)
        where = "--max-size"
    ffmpeg, ffprobe = _find_ffmpeg(getattr(config, "ffmpeg_path", "") or "")
    if not (ffmpeg and ffprobe):
        err_console.print("[red]ffmpeg not found.[/red] Put ffmpeg.exe and ffprobe.exe next to spindoctor.exe, "
                          "or set ffmpeg_path (spindoctor config set ffmpeg_path <path to ffmpeg.exe>).")
        sys.exit(1)
    try:
        plans = plan_conversions(config, ffprobe, list(filenames) or None, max_size=box)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    todo = [p for p in plans if not p.blocked]
    if not plans:
        console.print("Every enabled intro video plays in HyperSpin: nothing to convert.")
        return
    for plan in plans:
        name = escape(plan.filename)
        if plan.blocked:
            console.print(f"[yellow]skipped:[/yellow] {name}: {escape(plan.blocked)}")
            continue
        if plan.copy_picture:
            picture = f"picture {plan.picture} copied as it is"
        elif plan.size:
            picture = f"picture {plan.picture} re-encoded as H.264 {plan.size[0]}x{plan.size[1]}"
        else:
            picture = f"picture {plan.picture} re-encoded as H.264, same size"
        sound = ("no sound" if not plan.sound
                 else f"sound {plan.sound} copied" if plan.copy_sound
                 else f"sound {plan.sound} converted to AAC {CONVERT_SOUND_KBPS} kb/s"
                 + (" stereo" if plan.downmix else ""))
        console.print(f"{name} → [cyan]{escape(plan.output)}[/cyan]: {picture}; {escape(sound)}"
                      + (f"; the original becomes Disabled\\{escape(plan.original)}"
                         if plan.original != plan.filename else ""))
    if not todo:
        sys.exit(1)
    copied = sum(1 for p in todo if p.copy_picture)
    minutes = sum(p.seconds for p in todo) / 60
    fitted = f"fitted into {box[0]}x{box[1]} ({where})" if box else "at their own size"
    console.print(
        f"\n{len(todo)} video(s), {minutes:.0f} min in all: {copied} keep their picture as it is (nothing lost); "
        f"{len(todo) - copied} have it re-encoded to H.264 at a quality that looks the same "
        f"(CRF {CONVERT_CRF}), {fitted}. Each original moves to Disabled\\, never deleted."
    )
    if not apply_changes:
        console.print("[dim]Re-run with --apply to convert. Re-encoding takes a while and uses most of "
                      "the processor: convert when nobody is playing.[/dim]")
        return

    for name in remove_leftovers(config):
        console.print(f"[dim]Removed {escape(name)}, which a conversion that was cut off left behind.[/dim]")
    failed = 0
    with asked_to_stop() as stopped:
        for n, plan in enumerate(todo, 1):
            console.print(f"({n}/{len(todo)}) Converting {escape(plan.filename)} …")
            started = time.monotonic()
            try:
                why = convert_video(config, plan, ffmpeg, ffprobe, stopped)
            except KeyboardInterrupt:
                console.print(f"[yellow]Stopped.[/yellow] {escape(plan.filename)} is as it was, and "
                              f"{n - 1 - failed} of {len(todo)} are converted.")
                sys.exit(1)
            took = time.monotonic() - started
            if why:
                failed += 1
                console.print(f"  [red]✗[/red] {escape(why)}")
            else:
                console.print(f"  [green]✓[/green] {escape(plan.output)} "
                              f"({int(took // 60)}:{int(took % 60):02d}); the original is in Disabled\\"
                              + (f" as {escape(plan.original)}" if plan.original != plan.filename else ""))
    console.print(f"\nConverted {len(todo) - failed} of {len(todo)}. "
                  "'spindoctor introvideo restore <name>' puts an original back.")
    if failed < len(todo) and target_problem(config):
        console.print("The intro HyperSpin plays now is still one it can't play: put one it plays in its "
                      "place with [cyan]spindoctor introvideo swap --apply[/cyan]")
    if failed or len(todo) < len(plans):
        sys.exit(1)


@introvideo_group.command("install-autorun")
@click.option("--delay-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Swap this many minutes after HyperSpin's intro video ends "
                   "or is skipped (0 = as soon as it has). Default: what the "
                   "task was set to before, or 2.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the launcher files and register the Windows "
                   "Task Scheduler task. Without this flag, only a "
                   "preview is printed.")
def introvideo_install_autorun(delay_minutes, apply_changes):
    """Register a Windows logon task that runs 'swap --apply' automatically.

    \b
    No dependency on HyperSpin, RocketLauncher, or HyperHQ — this is a
    plain Windows Task Scheduler entry (task name 'SpinDoctor Intro Swap')
    that runs a small hidden script at every login. Windows-only.

    \b
    The script waits for HyperSpin's intro to end, then --delay-minutes
    more, before SpinDoctor loads, so the swap never makes the intro
    stutter; the new video plays the next time HyperSpin starts. If
    HyperSpin hasn't started 10 minutes after login, it swaps then.
    """
    from . import autostart
    from .introvideo import IntroVideoError, install_autorun

    config = _cfg()
    try:
        result = install_autorun(config, apply=apply_changes, delay_minutes=delay_minutes)
    except IntroVideoError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    except autostart.NotSupportedError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    except (ValueError, RuntimeError) as exc:
        err_console.print(f"[red]Could not register the logon task:[/red] {exc}")
        sys.exit(1)

    if not apply_changes:
        console.print(f"Would write [cyan]{result.bat_path}[/cyan] and [cyan]{result.vbs_path}[/cyan]")
        console.print(f"Would register Task Scheduler task [cyan]{result.task_name}[/cyan] (ONLOGON)")
        console.print(f"It would swap {result.minutes:g} minute(s) after HyperSpin's intro video ends.")
        console.print("[dim]Re-run with --apply to commit.[/dim]")
        return

    console.print(f"[green]✓[/green] wrote {result.bat_path}")
    console.print(f"[green]✓[/green] wrote {result.vbs_path}")
    console.print(f"[green]✓[/green] registered Task Scheduler task [cyan]{result.task_name}[/cyan]")
    if result.output:
        console.print(f"[dim]{result.output}[/dim]")
    console.print(f"[dim]At each login it swaps {result.minutes:g} minute(s) after HyperSpin's "
                  "intro video ends.[/dim]")


@introvideo_group.command("uninstall-autorun")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Remove the Windows Task Scheduler task. Without this "
                   "flag, only the current status is printed.")
def introvideo_uninstall_autorun(apply_changes):
    """Remove the Windows logon task registered by 'install-autorun'.

    \b
    Without --apply, also doubles as a status check: reports whether the
    task is registered, and if so, whether it's out of date (an older
    SpinDoctor set it up, or a file it runs is gone). That is fixed by
    re-running 'install-autorun --apply', not by removing it first.
    """
    from . import autostart
    from .introvideo import autorun_status, uninstall_autorun

    try:
        result = uninstall_autorun(apply=apply_changes)
    except autostart.NotSupportedError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    except RuntimeError as exc:
        err_console.print(f"[red]Could not remove the logon task:[/red] {exc}")
        sys.exit(1)

    if not apply_changes:
        if result.registered:
            console.print(f"Would remove Task Scheduler task [cyan]{result.task_name}[/cyan]")
            if autorun_status().stale:
                console.print(
                    "[yellow]Note: this task is out of date[/yellow]: an older SpinDoctor "
                    "set it up, or a file it runs is gone. If you want to fix it rather "
                    "than remove it, run [cyan]introvideo install-autorun --apply[/cyan] instead."
                )
            console.print("[dim]Re-run with --apply to commit.[/dim]")
    if not (result.registered or result.removed):
        console.print(f"[dim]Task '{result.task_name}' is not registered — nothing to remove.[/dim]")
        return
    if not apply_changes:
        return

    console.print(f"[green]✓[/green] removed Task Scheduler task [cyan]{result.task_name}[/cyan]")
    if result.output:
        console.print(f"[dim]{result.output}[/dim]")


@cli.group("boot-intros")
def boot_intros_group():
    """Turn consoles' own start-up logos on or off, emulator by emulator.

    \b
    A console's start-up logo (the Game Boy's "Nintendo", the PlayStation
    logo, the GameCube cube) comes from its boot ROM or BIOS, and each
    emulator has its own setting for playing it before a game. 'list' shows
    every emulator RocketLauncher starts that has such a setting; 'on' and
    'off' change it for all of them, or only for the ones named. Both
    preview until --apply. Turning a logo on is refused where the boot ROM
    or BIOS it needs isn't found, and the missing file is named instead.
    Close the emulators first: some write their settings back on exit.
    """


def _boot_intro_state(target) -> str:
    if target.problem:
        return "[yellow]?[/yellow]"
    state = target.state
    if state is None:
        return "[yellow]mixed[/yellow]"
    return "[green]on[/green]" if state else "[dim]off[/dim]"


def _boot_intro_needs(target) -> str:
    if not target.setting.has_needs:
        return "[dim]nothing extra[/dim]"
    if not target.missing:
        return "[green]found[/green]"
    missing = ", ".join(target.missing_short())
    if target.found:
        return f"[yellow]missing {missing}[/yellow]"
    return f"[red]missing {missing}[/red]"


@boot_intros_group.command("list")
def boot_intros_list():
    """List the emulators with a start-up logo setting, and whether it is on."""
    from .boot_intros import survey

    found = survey(_cfg())
    if not found.targets and not found.no_setting:
        console.print("[dim]No emulators found. Check rocketlauncher_dir (or emulators_dir) "
                      "with 'spindoctor config show'.[/dim]")
        return
    if found.targets:
        tbl = Table(title="Console start-up logos", box=box.ROUNDED)
        tbl.add_column("Name", style="cyan")
        tbl.add_column("Emulator")
        tbl.add_column("Consoles")
        tbl.add_column("Logo")
        tbl.add_column("Boot ROM / BIOS")
        for t in found.targets:
            tbl.add_row(t.setting.id, t.label, t.setting.consoles,
                        _boot_intro_state(t), _boot_intro_needs(t))
        console.print(tbl)
        for t in found.targets:
            if t.problem:
                console.print(f"[yellow]{t.label}:[/yellow] {t.problem}")
            off, on = t.games_off_on()
            if off or on:
                console.print(f"[dim]{t.label}: {len(t.game_files)} game(s) have their own options "
                              f"file, which RetroArch reads instead ({len(on)} on, {len(off)} off)[/dim]")
    if found.no_setting:
        console.print("[dim]No start-up logo setting: "
                      + ", ".join(sorted({n.name for n in found.no_setting})) + "[/dim]")
    console.print("[dim]Change them with 'boot-intros on' / 'boot-intros off' "
                  "(all, or NAME ...), then --apply.[/dim]")


def _boot_intros_set(names, apply_changes: bool, turn_on: bool, game_files: bool) -> None:
    from .boot_intros import BootIntroError, plan, select, survey, write_plan

    config = _cfg()
    try:
        targets = select(survey(config), names)
    except BootIntroError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    if not targets:
        console.print("[dim]No emulator with a start-up logo setting found.[/dim]")
        return
    result = plan(targets, turn_on, game_files=game_files)
    word = "on" if turn_on else "off"
    for t in result.targets():
        console.print(f"[cyan]{t.label}[/cyan] [dim]({t.setting.consoles})[/dim]")
        for c in (c for c in result.changes if c.target is t):
            was = "not set" if c.old is None else c.old
            verb = "Set" if apply_changes else "Would set"
            console.print(f"  {verb} {c.key} = {c.new} (now {was}) in {c.file}")
        if turn_on and t.missing:
            console.print(f"  [yellow]note:[/yellow] not found, so those games start without "
                          f"it: {'; '.join(t.missing)}")
    for t in result.already:
        console.print(f"[dim]already {word}: {t.label}[/dim]")
    for t, why in result.refused:
        console.print(f"[yellow]not changed:[/yellow] {t.label}: {why}")
    for t, paths in result.kept:
        state = "off" if turn_on else "on"
        console.print(f"[dim]kept {state} by their own options file ({t.label}; --game-files "
                      f"changes them too): {', '.join(p.stem for p in paths)}[/dim]")
    if not result.changes:
        return
    if not apply_changes:
        console.print("[dim]Re-run with --apply to commit.[/dim]")
        return
    failed = False
    for w in write_plan(result, config):
        if w.error:
            failed = True
            err_console.print(f"[red]Could not write {w.file}:[/red] {w.error}")
        elif w.backup:
            console.print(f"[green]✓[/green] {w.file} [dim](backup: {w.backup.name})[/dim]")
        else:
            console.print(f"[green]✓[/green] {w.file}")
    if failed:
        sys.exit(1)


_GAME_FILES_HELP = ("Also change the per-game and per-folder .opt files beside a RetroArch "
                    "core's own. RetroArch reads those instead of the core's file, and one "
                    "can keep a game the console BIOS refuses off it, so by default they "
                    "keep their own setting.")


@boot_intros_group.command("on")
@click.argument("names", nargs=-1)
@click.option("--game-files", is_flag=True, help=_GAME_FILES_HELP)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the settings. Without this flag, only a preview is printed.")
def boot_intros_on(names, game_files, apply_changes):
    """Play the consoles' start-up logos (all emulators, or the NAMEs given).

    \b
    NAME is a name from 'boot-intros list' (gambatte, duckstation, ...),
    an emulator folder or a RocketLauncher emulator name. An emulator whose
    boot ROM or BIOS isn't found is left as it is, and the file is named.
    Like the real consoles, a BIOS can refuse some games: the Genesis TMSS
    ROM locks up a cartridge without "SEGA" in its header.
    """
    _boot_intros_set(names, apply_changes, turn_on=True, game_files=game_files)


@boot_intros_group.command("off")
@click.argument("names", nargs=-1)
@click.option("--game-files", is_flag=True, help=_GAME_FILES_HELP)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the settings. Without this flag, only a preview is printed.")
def boot_intros_off(names, game_files, apply_changes):
    """Skip the consoles' start-up logos (all emulators, or the NAMEs given).

    \b
    NAME is a name from 'boot-intros list' (gambatte, duckstation, ...),
    an emulator folder or a RocketLauncher emulator name.
    """
    _boot_intros_set(names, apply_changes, turn_on=False, game_files=game_files)


@cli.group("stats-report", invoke_without_command=True)
@_single_system_option("--system", default=None,
              help="Restrict the view to one source system.")
@click.option("--top", "top_n", type=int, default=10,
              help="How many entries in the Top tables (default 10).")
@click.option("--by-system", is_flag=True,
              help="Show only the per-system breakdown.")
@click.option("--recent", "recent_only", is_flag=True,
              help="Show only the most-recently-played view.")
@click.option("--export", "export_csv_path", type=click.Path(dir_okay=False), default=None,
              help="Write the full stats table to PATH as CSV.")
@click.option("--json", "export_json_path", type=click.Path(dir_okay=False), default=None,
              help="Write the full stats table to PATH as JSON.")
@click.pass_context
def stats_report_group(ctx, system, top_n, by_system, recent_only,
                       export_csv_path, export_json_path):
    """Playtime / launch-stats reporting from RocketLauncher.

    \b
    Aggregates every per-system Statistics.ini file into a single view
    of how long the user has actually played each game.

    Sessions are real plays. RocketLauncher saves each game's play count
    two below the real number (-1 after one play, 0 after two), so the
    counts read from Data/Statistics get 2 added, and averages are worked
    out again from them. The exports use the same numbers.

    \b
      spindoctor stats-report                 overall summary
      spindoctor stats-report --system MAME   one-system view
      spindoctor stats-report --by-system     per-system breakdown
      spindoctor stats-report --recent        recently-played list
      spindoctor stats-report --export X.csv  full CSV dump
      spindoctor stats-report --json X.json   JSON dump
      spindoctor stats-report build-wheel     synthetic Most Played wheel
    """
    if ctx.invoked_subcommand is not None:
        return
    _stats_report_show(system, top_n, by_system, recent_only,
                       export_csv_path, export_json_path)


def _stats_report_show(system, top_n, by_system, recent_only,
                       export_csv_path, export_json_path):
    from .playtime import (
        aggregate_by_system, export_csv, export_json,
        format_duration, load_all_playtime, most_recent,
        top_games, total_seconds, total_sessions,
    )
    config = _checked_cfg()

    read_warnings: list[str] = []
    stats = load_all_playtime(config, warnings=read_warnings)
    for w in read_warnings:
        console.print(f"[yellow]WARNING:[/yellow] {escape(w)}")
    if not stats:
        if not config.rocketlauncher_dir:
            console.print(
                "[yellow]No RocketLauncher statistics found.[/yellow] "
                "rocketlauncher_dir is not configured — set it in the Setup tab or run: "
                "[cyan]spindoctor config set rocketlauncher_dir <path>[/cyan]"
            )
        else:
            console.print(
                "[yellow]No RocketLauncher statistics found yet.[/yellow] "
                "Launch games in HyperSpin to generate statistics."
            )
        return

    if export_csv_path:
        path = export_csv(stats, Path(export_csv_path))
        console.print(f"[green]+[/green] CSV: [cyan]{path}[/cyan]")
    if export_json_path:
        path = export_json(stats, Path(export_json_path))
        console.print(f"[green]+[/green] JSON: [cyan]{path}[/cyan]")
    if export_csv_path or export_json_path:
        return

    if system:
        scoped = [s for s in stats if s.system.lower() == system.lower()]
        if not scoped:
            console.print(f"[yellow]No statistics for '{system}'.[/yellow]")
            return
        console.print(
            f"[bold]{system}[/bold] — total "
            f"{format_duration(total_seconds(scoped))} across "
            f"{total_sessions(scoped)} session(s)"
        )
        tbl = Table(title=f"Top {top_n} most played — {system}", box=box.ROUNDED)
        tbl.add_column("Game", style="yellow")
        tbl.add_column("Total", justify="right")
        tbl.add_column("Sessions", justify="right")
        tbl.add_column("Avg", justify="right")
        tbl.add_column("Last played", style="dim")
        for s in top_games(scoped, n=top_n, scope=system):
            last = s.last_played.strftime("%Y-%m-%d %H:%M") if s.last_played else "—"
            tbl.add_row(
                escape(s.game),
                format_duration(s.total_seconds),
                str(s.times_played),
                format_duration(s.average_seconds),
                last,
            )
        console.print(tbl)
        return

    if recent_only:
        tbl = Table(title=f"Top {top_n} most recently played", box=box.ROUNDED)
        tbl.add_column("Last played", style="cyan")
        tbl.add_column("System")
        tbl.add_column("Game", style="yellow")
        tbl.add_column("Total", justify="right")
        for s in most_recent(stats, n=top_n):
            tbl.add_row(
                s.last_played.strftime("%Y-%m-%d %H:%M") if s.last_played else "—",
                s.system, escape(s.game), format_duration(s.total_seconds),
            )
        console.print(tbl)
        return

    by_sys = aggregate_by_system(stats)
    if by_system:
        console.print(_playtime_system_table(by_sys, "Per-system playtime"))
        return

    # Default: full summary view
    played = [s for s in stats if s.times_played > 0 or s.total_seconds > 0]
    head = Table.grid(padding=(0, 2))
    head.add_row("[bold]Total playtime:[/bold]", format_duration(total_seconds(stats)))
    head.add_row("[bold]Unique games:[/bold]", str(len(played)))
    head.add_row("[bold]Sessions:[/bold]", str(total_sessions(stats)))
    if by_sys:
        head.add_row(
            "[bold]Top system:[/bold]",
            f"{by_sys[0].system}  ({format_duration(by_sys[0].total_seconds)})",
        )
    console.print(Panel(head, title="Playtime"))

    tbl = Table(title=f"Top {top_n} most played", box=box.ROUNDED)
    tbl.add_column("Game", style="yellow")
    tbl.add_column("System", style="cyan")
    tbl.add_column("Total", justify="right")
    tbl.add_column("Sessions", justify="right")
    for s in top_games(stats, n=top_n):
        tbl.add_row(
            escape(s.game), s.system,
            format_duration(s.total_seconds),
            str(s.times_played),
        )
    console.print(tbl)

    rec_tbl = Table(title=f"Top {top_n} most recently played", box=box.ROUNDED)
    rec_tbl.add_column("Last played", style="cyan")
    rec_tbl.add_column("Game", style="yellow")
    rec_tbl.add_column("System")
    for s in most_recent(stats, n=top_n):
        rec_tbl.add_row(
            s.last_played.strftime("%Y-%m-%d %H:%M") if s.last_played else "—",
            escape(s.game), s.system,
        )
    console.print(rec_tbl)

    console.print(_playtime_system_table(by_sys, "Per-system summary"))


@stats_report_group.command("build-wheel")
@click.option("--limit", type=int, default=20,
              help="Top-N games to include (default 20).")
@click.option("--target-system", default="Most Played",
              help="Synthetic system name (default 'Most Played').")
@click.option("--media-mode",
              type=click.Choice(["link", "symlink", "copy", "auto", "none"]),
              default="auto")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write to a staging directory instead of hyperspin_dir.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually write the wheel (default is dry-run).")
@click.option("--verbose", "-v", is_flag=True,
              help="Show each media file mirrored.")
def stats_report_build_wheel(limit, target_system, media_mode,
                             output_dir, apply_changes, verbose):
    """Build a synthetic 'Most Played' HyperSpin wheel from playtime stats.

    \b
    Mirrors `recent rebuild` — top-N games by total playtime, written
    as a synthetic system with hardlinked media + per-game launchers
    that route back through RocketLauncher.  The first build also adds the
    wheel to the Main Menu; later ones leave the menu alone, so a wheel you
    took off it stays off ([cyan]mainmenu add[/cyan] puts it back).

    Dry-run by default.  Pass [cyan]--apply[/cyan] to write.
    """
    from .medialink import LinkMode
    from .playtime import (
        build_most_played_wheel, format_duration, preview_most_played,
    )
    config = _checked_cfg()

    if not apply_changes:
        read_warnings: list[str] = []
        rows = preview_most_played(config, target_system, limit, read_warnings)
        for w in read_warnings:
            console.print(f"[yellow]WARNING:[/yellow] {escape(w)}")
        console.print(f"[yellow]DRY RUN[/yellow] — would build "
                      f"[cyan]{target_system}[/cyan] with {len(rows)} entries:")
        if rows:
            tbl = Table(box=box.ROUNDED)
            tbl.add_column("Game", style="yellow")
            tbl.add_column("System", style="cyan")
            tbl.add_column("Total", justify="right")
            for s in rows:
                tbl.add_row(escape(s.game), s.system, format_duration(s.total_seconds))
            console.print(tbl)
        console.print("[dim]Re-run with --apply to write changes.[/dim]")
        return

    # --output-dir stages only the HyperSpin-side artifacts (Databases + Media)
    # into a scratch tree, exactly like `mainmenu`/`generate-config`, while the
    # games and their media are still read from the live hyperspin_dir. It must
    # never touch the live RocketLauncher install — writing (and, worse,
    # pruning) PCLauncher INIs there would delete real per-game launchers that
    # aren't in the staged set. So when staging we skip launcher writes.
    staging = bool(output_dir)

    if not staging:
        _warn_rocketlauncher_dir(config)
    skip_media = media_mode == "none"
    mode = LinkMode.AUTO if skip_media else LinkMode(media_mode)
    from ._testrun import ActiveRunError
    try:
        summary = build_most_played_wheel(
            config,
            target_system=target_system,
            limit=limit,
            media_mode=mode,
            skip_media=skip_media,
            skip_launchers=staging,
            verbose=verbose,
            output_dir=Path(output_dir) if staging else None,
        )
    except ActiveRunError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    if staging:
        console.print(
            "[dim]Staging to --output-dir: nothing was written in the live folders; "
            "PCLauncher launcher INIs were skipped so the live RocketLauncher "
            "install is left untouched.[/dim]"
        )
    _print_synth_summary(
        "Most Played", summary,
        ini_skip_reason="staging to --output-dir" if staging else None,
    )
    if not staging:
        _sync_ledblinky_collection(config, target_system, True)
    if summary.media_errors:
        sys.exit(1)


@stats_report_group.command("clear-wheel")
@click.option("--target-system", default="Most Played",
              help="Synthetic system name to clear (default 'Most Played').")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually delete files (default: dry-run preview).")
def stats_report_clear_wheel(target_system, apply_changes):
    """Remove the synthetic Most Played wheel from disk.

    \b
    Dry-run by default — prints what would be removed without touching disk.
    Pass --apply to commit the deletion.

    \b
    Removes:
      * Databases/<Most Played>/<Most Played>.xml
      * All media files under Media/<Most Played>/
      * PCLauncher INIs under <RocketLauncher>/Modules/PCLauncher/<Most Played>/

    All of it is backed up first, for [cyan]scrub-restore[/cyan].
    RocketLauncher Statistics.ini files are never modified — the wheel
    can be rebuilt at any time with [cyan]stats-report build-wheel --apply[/cyan].
    """
    _clear_synthetic_wheel(target_system, apply_changes)


def _back_up_before_clearing(config, wheel: str, apply_changes: bool, favorites: bool = False) -> None:
    """Back *wheel* up before it is cleared, and say so. Ends the command, with
    nothing deleted, when that fails."""
    from ._errors import humanize_oserror
    from .scrub import back_up_before_clearing

    try:
        for line in back_up_before_clearing(config, wheel, apply=apply_changes, favorites=favorites):
            console.print(escape(line), highlight=False)
    except OSError as exc:
        console.print(f"[red]Not changed:[/red] {escape(humanize_oserror(exc, action='make the backup'))}")
        raise SystemExit(1)


def _clear_synthetic_wheel(target, apply_changes):
    from .recent import clear_wheel_artifacts
    config = _cfg()
    _print_dry_run(apply_changes, "No files will be deleted.")
    _back_up_before_clearing(config, target, apply_changes)
    summary = clear_wheel_artifacts(config, target, dry_run=not apply_changes)
    _print_clear_wheel_summary(target, summary, apply_changes)


def _playtime_system_table(systems, title):
    from .playtime import format_duration

    tbl = Table(title=title, box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("Total", justify="right")
    tbl.add_column("Games", justify="right")
    tbl.add_column("Sessions", justify="right")
    for s in systems:
        tbl.add_row(
            s.system,
            format_duration(s.total_seconds),
            str(s.unique_games_played),
            str(s.times_played),
        )
    return tbl


def _collect_stat_files(rl: Path) -> list[Path]:
    """Return all RocketLauncher Statistics.ini paths across every known layout
    (:func:`spindoctor.playtime.stat_files`)."""
    from .playtime import stat_files

    return stat_files(rl)


def _scrub_backup(
    backup_dir: Path,
    do_favorites: bool,
    do_stats: bool,
    config,
    do_hs_favorites: bool = False,
    stat_paths: "Optional[list[Path]]" = None,
) -> tuple[Path, list[dict]]:
    """Copy everything ``scrub`` deletes or edits into a new ``scrub-<timestamp>``
    folder; returns it with the entries of its ``manifest.json``.

    The folder is made even when there is nothing to copy. *stat_paths* limits
    the statistics backup to those files (a scrub of picked games), so
    ``scrub-restore`` can't roll back other wheels' plays.
    """
    from .scrub import back_up, files_to_back_up, stamp

    files = files_to_back_up(config, favorites=do_favorites, stats=do_stats,
                             hs_favorites=do_hs_favorites, stat_paths=stat_paths)
    return back_up(files, backup_dir / f"scrub-{stamp()}")


def _refuse_stats_change_while_playing(apply_changes: bool) -> None:
    """Exit when a running game or launch test would undo cleared statistics,
    or its own recovery bring them back; a preview only mentions the game."""
    from ._testrun import ActiveRunError, refuse_during_test_run
    from .statsclear import rocketlauncher_running

    if rocketlauncher_running():
        if apply_changes:
            console.print(
                "[red]Not changed:[/red] RocketLauncher is running.  It writes its "
                "statistics back when the game closes, which would undo this.  "
                "Close the game, then run it again."
            )
            raise SystemExit(1)
        console.print("[yellow]RocketLauncher is running; --apply waits until it's closed.[/yellow]")
    if apply_changes:
        try:
            refuse_during_test_run("clear play statistics")
        except ActiveRunError as exc:
            console.print(f"[red]Not changed:[/red] {escape(str(exc))}")
            raise SystemExit(1)


def _plan_picked_stats(config, systems, games, keep, apply_changes):
    """Plan ``scrub --stats`` for picked wheels / games; exits on a refusal."""
    from .statsclear import StatsSelection, plan_stats_clear

    _refuse_stats_change_while_playing(apply_changes)
    plan = plan_stats_clear(
        Path(config.rocketlauncher_dir),
        StatsSelection(tuple(systems), tuple(games), tuple(keep)),
    )
    for name in plan.unmatched_systems:
        console.print(f"[yellow]No statistics file for a wheel matching --system \"{escape(name)}\".[/yellow]")
    for name in plan.unmatched_games:
        console.print(f"[yellow]No game matching --game \"{escape(name)}\" on the wheels picked.[/yellow]")
    if plan.unmatched_keep:
        names = ", ".join(f'"{escape(n)}"' for n in plan.unmatched_keep)
        console.print(
            f"[{'red' if apply_changes else 'yellow'}]--keep-game {names} matches no game "
            "on the wheels picked, so nothing would be kept for it.  Check the name "
            "(`stats-report --export FILE.csv` lists them).[/]"
        )
        if apply_changes:
            console.print("[red]Not changed.[/red]")
            raise SystemExit(1)
    return plan


def _scrub_picked_stats(config, plan, apply_changes: bool) -> None:
    """Print and (with --apply) write a :func:`statsclear.plan_stats_clear` plan."""
    from .playtime import format_duration
    from .statsclear import apply_stats_clear

    rl = Path(config.rocketlauncher_dir)

    def rel(path: Path) -> str:
        try:
            return str(path.relative_to(rl))
        except ValueError:
            return str(path)

    for msg in plan.skipped:
        console.print(f"[yellow]{escape(msg)}[/yellow]")
    cleared = plan.cleared
    if not cleared:
        console.print("[bold]Statistics:[/bold] No game matches; nothing to clear.")
        return
    if apply_changes:
        errors = apply_stats_clear(plan)
        if errors:
            console.print("[red]Statistics not changed:[/red]")
            for err in errors:
                console.print(f"  [red]{escape(err)}[/red]")
            raise SystemExit(1)

    verb = "Would clear" if not apply_changes else "Cleared"
    wheel_changes = [c for c in plan.changes if c.cleared]
    console.print(
        f"[bold]Statistics:[/bold] {verb} {len(cleared)} game{'' if len(cleared) == 1 else 's'} "
        f"from {len(wheel_changes)} wheel file(s), "
        f"{format_duration(plan.cleared_seconds)} of play time:"
    )
    for c in wheel_changes:
        names = [g.game for g in c.cleared]
        detail = (", ".join(escape(n) for n in names) if len(names) <= 5
                  else f"{len(names)} games")
        seconds = sum(g.seconds for g in c.cleared)
        console.print(f"  [dim]{escape(rel(c.path))}[/dim]: {detail} ({format_duration(seconds)})")
    if plan.kept:
        shown = ", ".join(f"{escape(g)} ({escape(s)})" for s, g in plan.kept[:12])
        more = f" and {len(plan.kept) - 12} more" if len(plan.kept) > 12 else ""
        console.print(f"[bold]Kept:[/bold] {shown}{more}")
    for c in plan.changes:
        if not c.cleared:
            console.print(
                f"  {'Would update' if not apply_changes else 'Updated'} "
                f"[dim]{escape(rel(c.path))}[/dim]: last played list and top-ten tables"
            )
    console.print(
        "[dim]The Recently Played and Most Played wheels list the cleared games until "
        "rebuilt: spindoctor recent rebuild --apply and spindoctor stats-report "
        "build-wheel --apply (GUI: Custom Wheels).[/dim]"
    )


@cli.group("autorefresh")
def autorefresh_group():
    """Refresh Favorites, Recently Played, and Most Played at each Windows login.

    \b
    A Windows Task Scheduler logon task ('SpinDoctor Refresh Wheels') runs a
    small hidden script from ~/.spindoctor. It waits for HyperSpin's intro
    to end, then runs 'fav rebuild', 'recent rebuild', and 'stats-report
    build-wheel' at the lowest priority. Windows-only.
    """


@autorefresh_group.command("schedule")
@click.option("--delay-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Refresh this many minutes after HyperSpin's intro video ends "
                   "or is skipped (0 = as soon as it has). Default: what the "
                   "task was set to before, or 2.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the launcher files and register the task "
                   "(default: preview).")
def autorefresh_schedule(delay_minutes, apply_changes):
    """Turn the login refresh on, or update it.

    The wait is before SpinDoctor loads, so the refresh never makes the intro
    stutter. If HyperSpin hasn't started 10 minutes after login, it runs then.
    Run it again after moving SpinDoctor or to change the wait.
    """
    from . import autostart
    from .autorefresh import schedule

    _print_dry_run(apply_changes, "Nothing will be written or registered.")
    try:
        task = schedule(apply=apply_changes, delay_minutes=delay_minutes)
    except autostart.NotSupportedError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    except (ValueError, RuntimeError, OSError) as exc:
        err_console.print(f"[red]Could not turn on the login refresh:[/red] {escape(str(exc))}")
        sys.exit(1)
    if not apply_changes:
        console.print(f"Would write [cyan]{escape(str(task.bat_path))}[/cyan] and "
                      f"[cyan]{escape(str(task.vbs_path))}[/cyan]")
        console.print("Would register Task Scheduler task [cyan]SpinDoctor Refresh Wheels[/cyan], which refreshes "
                      f"the wheels {task.minutes:g} minute(s) after HyperSpin's intro video ends.")
        return
    console.print(f"[green]✓[/green] wrote {escape(str(task.bat_path))}")
    console.print(f"[green]✓[/green] wrote {escape(str(task.vbs_path))}")
    console.print("[green]✓[/green] registered Task Scheduler task [cyan]SpinDoctor Refresh Wheels[/cyan]")
    if task.output:
        console.print(f"[dim]{escape(task.output)}[/dim]")
    console.print(f"[dim]From the next login, it refreshes the wheels {task.minutes:g} minute(s) after HyperSpin's "
                  "intro video ends.[/dim]")


@autorefresh_group.command("remove")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Remove the task (default: preview).")
def autorefresh_remove(apply_changes):
    """Turn the login refresh off. The wheels stay as they are."""
    from . import autostart
    from .autorefresh import remove

    _print_dry_run(apply_changes, "Nothing will be removed.")
    try:
        task = remove(apply=apply_changes)
    except autostart.NotSupportedError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    except RuntimeError as exc:
        err_console.print(f"[red]Could not turn off the login refresh:[/red] {escape(str(exc))}")
        sys.exit(1)
    if not task.registered:
        console.print("[dim]The login refresh is off already: nothing to remove.[/dim]")
        return
    console.print(f"{'[green]✓[/green] removed' if apply_changes else 'Would remove'} Task Scheduler task "
                  "[cyan]SpinDoctor Refresh Wheels[/cyan]")
    if task.output:
        console.print(f"[dim]{escape(task.output)}[/dim]")


@autorefresh_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
def autorefresh_status(as_json):
    """Show the three wheels, when each was refreshed, and the login refresh."""
    from . import autostart
    from .autorefresh import status, wheels
    from .favorites import load_store

    config = _cfg()
    rows = wheels(config, load_store().target_system)
    problem, task = "", None
    try:
        task = status()
    except autostart.NotSupportedError:
        problem = "Windows only"
    except RuntimeError as exc:
        problem = str(exc)
    if as_json:
        click.echo(json.dumps({
            "wheels": [row._asdict() for row in rows],
            "login_refresh": task._asdict() if task else None,
            "problem": problem,
        }, indent=2))
        return
    tbl = Table(title="Wheels SpinDoctor builds", box=box.ROUNDED)
    tbl.add_column("Wheel", style="cyan")
    tbl.add_column("Games", justify="right")
    tbl.add_column("Refreshed")
    tbl.add_column("Main Menu")
    for row in rows:
        tbl.add_row(escape(row.name), "-" if row.games is None else str(row.games),
                    (row.refreshed or "never").replace("T", " "), row.main_menu)
    console.print(tbl)
    if task is None:
        console.print(f"Login refresh: [yellow]{escape(problem)}[/yellow]")
    elif not task.registered:
        console.print("Login refresh: off. Turn it on: [cyan]spindoctor autorefresh schedule --apply[/cyan]")
    elif task.stale:
        console.print("Login refresh: [yellow]out of date[/yellow]: an older SpinDoctor set it up, or a file it runs "
                      "is gone. Fix it: [cyan]spindoctor autorefresh schedule --apply[/cyan]")
    else:
        console.print(f"Login refresh: on, {task.minutes:g} minute(s) after HyperSpin's intro ends.")


@cli.command("scrub")
@click.option("--favorites", "scrub_favorites", is_flag=True,
              help="Clear the cross-system favorites store (favorites.json).")
@click.option("--stats", "scrub_stats", is_flag=True,
              help="Delete all RocketLauncher Statistics.ini files.")
@click.option("--hs-favorites", "scrub_hs_favorites", is_flag=True,
              help=(
                  "Clear per-system HyperSpin favorites: deletes "
                  "<System>_Favorites.ini and favorites.txt files, and strips "
                  "favorite=\"1\" attributes from system XML databases."
              ))
@click.option(
    "--backup-dir",
    type=click.Path(file_okay=False, writable=True, path_type=Path),
    default=None,
    metavar="DIR",
    help=(
        "Copy everything that is deleted or edited to DIR/scrub-<timestamp>/ "
        "first, the wheels and their themes included. Strongly recommended for "
        "--stats (Statistics.ini files are not regenerable). A dry run only "
        "says what it would copy."
    ),
)
@click.option("--system", "-s", "systems", multiple=True, metavar="NAME",
              help="Clear play statistics of these wheels only (repeatable; "
                   "* and ? wildcards).  Edits the files instead of deleting them.")
@click.option("--game", "-g", "stats_games", multiple=True, metavar="NAME",
              help="Clear these games only (repeatable; the name RocketLauncher "
                   "records, as in the wheel's database; * and ? wildcards).")
@click.option("--keep-game", "stats_keep", multiple=True, metavar="NAME",
              help="Clear every game except these (repeatable; * and ? "
                   "wildcards).  Combine with --system or --game to narrow it.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit changes — DESTRUCTIVE.  Default is dry-run preview.")
def scrub_cmd(scrub_favorites, scrub_stats, scrub_hs_favorites, backup_dir,
              systems, stats_games, stats_keep, apply_changes):
    """Destructively reset cabinet data.  Requires --apply.

    \b
    Without any flag, --favorites and --stats are both cleared (full scrub).
    --hs-favorites must always be requested explicitly.

    \b
    --system / --game / --keep-game clear play statistics of some wheels or
                     games only, e.g. test launches, and keep the rest:
                       scrub --stats --keep-game "Pac-Man" --keep-game "Galaga"
                       scrub --stats --system MAME --game "sf2*"
                     Each wheel's file loses those games; its total and
                     top-ten lists, and Global Statistics.ini's lists, are
                     rebuilt from what's left.  The Recently Played and Most
                     Played wheels stay: rebuild them afterward.

    \b
    Clearing play statistics, all or picked, is refused while RocketLauncher
    or a launch test is running.

    \b
    --favorites      Clear ~/.spindoctor/favorites.json and remove the
                     Favorites wheel from disk.

    \b
    --stats          Delete every RocketLauncher Statistics.ini file,
                     including Data/Statistics/Global Statistics.ini.
                     Also clears the Recently Played and Most Played wheels.
                     Scans three layouts: Settings/Global Statistics/,
                     Settings/<System>/Statistics.ini, Data/Statistics/.

    \b
    --hs-favorites   Clear per-system HyperSpin favorites so 'fav sync'
                     starts fresh. Deletes <System>_Favorites.ini and
                     favorites.txt files; strips favorite="1" from XML DBs,
                     each backed up first (backup_before_modify).

    \b
    --backup-dir     Copy everything to DIR/scrub-<timestamp>/ before deleting
                     it.  Use scrub-restore <folder> --apply to undo.

    \b
    WARNING: --stats is irreversible without a --backup-dir copy.
    """
    from .favorites import clear_favorites, clear_native_favorites, collect_native_fav_files, load_store
    from .recent import (
        clear_wheel_artifacts,
        DEFAULT_RECENT_SYSTEM,
    )
    from .playtime import DEFAULT_PLAYED_SYSTEM

    config = _cfg()

    picked = bool(systems or stats_games or stats_keep)
    stats_plan = None
    if picked:
        if scrub_favorites or scrub_hs_favorites:
            raise click.UsageError(
                "--system, --game and --keep-game pick play statistics only; "
                "clear favorites in a separate run."
            )
        scrub_stats = True
        if not config.rocketlauncher_dir:
            console.print(
                "[yellow]Stats scrub skipped:[/yellow] rocketlauncher_dir not configured."
            )
            return
        stats_plan = _plan_picked_stats(
            config, systems, stats_games, stats_keep, apply_changes,
        )

    # If neither --favorites nor --stats given, default both (--hs-favorites
    # is always opt-in and never included in the default-both case).
    if not scrub_favorites and not scrub_stats and not scrub_hs_favorites:
        scrub_favorites = scrub_stats = True

    if scrub_stats and stats_plan is None:
        _refuse_stats_change_while_playing(apply_changes)

    _print_dry_run(apply_changes, "No changes will be made.")

    if scrub_favorites:
        try:
            store = load_store()
        except ConfigUnreadableError as exc:
            console.print(f"[red]Favorites not cleared:[/red] {escape(str(exc))}")
            _mark_failed()
            if not (scrub_stats or scrub_hs_favorites):
                return
            scrub_favorites = False

    # ── Optional backup ───────────────────────────────────────────────────────
    if backup_dir and not (stats_plan is not None and not stats_plan.changes):
        from .scrub import files_to_back_up

        stat_paths = [c.path for c in stats_plan.changes] if stats_plan is not None else None
        if apply_changes:
            try:
                backup_folder, manifest = _scrub_backup(
                    backup_dir, scrub_favorites, scrub_stats, config,
                    do_hs_favorites=scrub_hs_favorites, stat_paths=stat_paths,
                )
            except OSError as exc:
                from ._errors import humanize_oserror
                console.print(
                    f"[red]Not changed:[/red] {escape(humanize_oserror(exc, action='make the backup'))}"
                )
                raise SystemExit(1)
            console.print(
                f"[green]✓ Backed up {len(manifest)} file(s) → "
                f"[bold]{backup_folder}[/bold][/green]"
            )
            console.print(
                f"  Restore with: [cyan]spindoctor scrub-restore \"{backup_folder}\" --apply[/cyan]"
            )
        else:
            n_files = len(files_to_back_up(
                config, favorites=scrub_favorites, stats=scrub_stats,
                hs_favorites=scrub_hs_favorites, stat_paths=stat_paths,
            ))
            console.print(f"Would back up {n_files} file(s) to a new scrub-<timestamp> "
                          f"folder in [bold]{backup_dir}[/bold] first.")

    # ── Cross-system favorites store ──────────────────────────────────────────
    if scrub_favorites:
        result = clear_favorites(store, config, dry_run=not apply_changes)
        verb = "Would clear" if not apply_changes else "Cleared"
        n = result.entries_cleared
        console.print(
            f"[bold]Favorites:[/bold] {verb} {n} entr{'y' if n == 1 else 'ies'} "
            f"from [dim]{result.store_path}[/dim]"
        )
        if result.wheel is not None:
            _print_clear_wheel_summary(store.target_system, result.wheel, apply_changes,
                                       stats_kept=not scrub_stats)

    # ── Per-system HyperSpin favorites ────────────────────────────────────────
    if scrub_hs_favorites:
        ini_files, txt_files, xml_files = collect_native_fav_files(config)
        verb = "Would delete" if not apply_changes else "Deleted"
        verb_strip = "Would strip" if not apply_changes else "Stripped"
        total = len(ini_files) + len(txt_files) + len(xml_files)
        if total == 0:
            console.print(
                "[bold]HyperSpin favorites:[/bold] No per-system favorite files found."
            )
        else:
            result_hs = clear_native_favorites(config, dry_run=not apply_changes)
            if ini_files or txt_files:
                n_flat = len(ini_files) + len(txt_files)
                console.print(
                    f"[bold]HyperSpin favorites:[/bold] {verb} "
                    f"{n_flat} favorite file(s):"
                )
                for f in sorted(ini_files + txt_files):
                    console.print(f"  [dim]{f}[/dim]")
            if xml_files:
                console.print(
                    f"[bold]HyperSpin favorites (XML):[/bold] {verb_strip} "
                    f"favorite=\"1\" from {result_hs.xml_games_cleared} game(s) "
                    f"across {len(xml_files)} database(s):"
                )
                for f in sorted(xml_files):
                    console.print(f"  [dim]{f}[/dim]")
            if result_hs.backups:
                console.print(
                    f"[dim]Backed up {len(result_hs.backups)} database(s) first "
                    "(backup_before_modify).[/dim]"
                )
            if result_hs.errors:
                for err in result_hs.errors:
                    console.print(f"  [red]{err}[/red]")
                _mark_failed()

    # ── Statistics ───────────────────────────────────────────────────────────
    if stats_plan is not None:
        _scrub_picked_stats(config, stats_plan, apply_changes)
    elif scrub_stats:
        if not config.rocketlauncher_dir:
            console.print(
                "[yellow]Stats scrub skipped:[/yellow] rocketlauncher_dir not configured."
            )
        else:
            rl = Path(config.rocketlauncher_dir)
            stat_files = _collect_stat_files(rl)

            verb = "Would delete" if not apply_changes else "Deleted"
            if stat_files:
                console.print(
                    f"[bold]Statistics:[/bold] {verb} {len(stat_files)} Statistics.ini file(s):"
                )
                for f in sorted(stat_files):
                    try:
                        rel = f.relative_to(rl)
                    except ValueError:
                        rel = f
                    console.print(f"  [dim]{rel}[/dim]")
                    if apply_changes:
                        try:
                            f.unlink()
                        except OSError as exc:
                            console.print(f"  [red]Error deleting {rel}: {exc}[/red]")
                            _mark_failed()
            else:
                console.print("[bold]Statistics:[/bold] No Statistics.ini files found.")

            # Also clear the synthetic wheel content so it doesn't show
            # stale entries after the stats are gone.
            for sys_name in (DEFAULT_RECENT_SYSTEM, DEFAULT_PLAYED_SYSTEM):
                summary = clear_wheel_artifacts(
                    config, sys_name, dry_run=not apply_changes
                )
                _print_clear_wheel_summary(sys_name, summary, apply_changes, stats_kept=False)


@cli.command("scrub-restore")
@click.argument(
    "backup_path",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the restore.  Default is dry-run preview.")
def scrub_restore_cmd(backup_path: Path, apply_changes: bool):
    """Restore files from a backup created by scrub --backup-dir.

    BACKUP_PATH is the timestamped folder produced by
    ``spindoctor scrub --backup-dir <dir>``,  e.g.
    ``E:\\Backups\\scrub-20260526_143012``, or the folder it is in, for the
    newest one there.

    Puts each file back where it was.  A file that changed since is copied
    first, to a before-restore-<timestamp> folder beside BACKUP_PATH.
    HyperSpin's per-system favorites are marked again in the databases there
    are now, so later edits stay.  Dry-run by default — pass --apply to commit.
    """
    import json as _json
    from ._errors import humanize_oserror
    from .scrub import MANIFEST, find_backup, keep_newer, plan_restore, restore

    found = find_backup(backup_path)
    if found is None:
        console.print(
            f"[red]Error:[/red] No manifest.json found in {backup_path}, and no "
            "scrub-<timestamp> backup inside it. Is this a scrub backup folder?"
        )
        raise SystemExit(1)
    if found != backup_path:
        console.print(f"Using the newest scrub backup in {backup_path}.")
        backup_path = found

    try:
        data = _json.loads((backup_path / MANIFEST).read_text(encoding="utf-8"))
        files = data.get("files", [])
        created = data.get("created", "unknown")
        steps = plan_restore(backup_path, files)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Error reading manifest:[/red] {exc}")
        raise SystemExit(1)

    console.print(
        f"[bold]Scrub backup:[/bold] {backup_path}  "
        f"([dim]created {created}[/dim])"
    )

    _print_dry_run(apply_changes)

    if not files:
        console.print("[yellow]No files in manifest — nothing to restore.[/yellow]")
        return
    config = _cfg()

    newer = [s for s in steps if s.newer]
    if newer and apply_changes:
        try:
            kept = keep_newer(backup_path, steps)
        except OSError as exc:
            console.print("[red]Nothing was restored:[/red] " + escape(humanize_oserror(
                exc, action="copy the files that changed since the backup")))
            raise SystemExit(1)
        console.print(
            f"Copied {len(newer)} file(s) that changed since the backup to [bold]{kept}[/bold]. "
            "Restoring from that folder puts them back."
        )
    elif newer:
        console.print(f"{len(newer)} file(s) changed since the backup. Would copy them to a "
                      "before-restore-<timestamp> folder beside it, then replace them:")
        for step in newer:
            console.print(f"  [dim]{step.dest}[/dim]")

    errors = 0
    groups: dict[str, int] = {}
    verb = "Would restore" if not apply_changes else "Restored"
    for step in steps:
        note = ""
        if apply_changes:
            try:
                note = restore(step, config)
            except (OSError, ValueError) as exc:
                console.print(f"  [red]Error restoring {escape(str(step.dest))}: {escape(str(exc))}[/red]")
                errors += 1
                continue
        elif step.edits == "marks":
            note = "its favorite marks only"
        if step.group:
            groups[step.group] = groups.get(step.group, 0) + 1
            continue
        console.print(f"  {verb}: [dim]{step.dest}[/dim]" + (f"  ({note})" if note else ""))
    for group, count in groups.items():
        console.print(f"  {verb}: {count} file(s) of the wheel folder [dim]{group}[/dim]")

    if apply_changes:
        if errors:
            console.print(f"[yellow]Restore finished with {errors} error(s).[/yellow]")
            _mark_failed()
        else:
            console.print(
                f"[green]✓ Restored {len(files)} file(s) from "
                f"[bold]{backup_path}[/bold][/green]"
            )



def _make_install_tools_bats(helpers=None) -> "dict[str, str]":
    """``{"<name>.bat": body}`` for *helpers* (default: every helper).

    The bodies run this executable's embedded workers.  Called at write time
    (not at module import) so that ``sys.executable`` resolves to the frozen
    GUI or CLI that the user actually ran.
    """
    from .toolkit_helpers import HELPERS

    return {f"{h.name}.bat": h.body() for h in (HELPERS if helpers is None else helpers)}


def _picked_helpers(tools, *, required: bool):
    """The helpers ``--tool`` names; exits 2 on an unknown name, or when
    *required* and nothing is picked (after listing what can be)."""
    from . import toolkit_helpers as th

    try:
        picked = th.pick(tools)
    except ValueError as exc:
        err_console.print(
            f"[red]Unknown helper(s):[/red] {exc}. Choose from: "
            + ", ".join(h.key for h in th.HELPERS)
        )
        sys.exit(2)
    if picked or not required:
        return picked
    console.print(
        "Pick the helpers to write with [cyan]--tool[/cyan] "
        "(repeat it, or separate names with commas):"
    )
    width = max(len(h.key) for h in th.HELPERS)
    for h in th.HELPERS:
        console.print(f"  [cyan]{h.key.ljust(width)}[/cyan]  {h.name}: {h.summary}")
    console.print(
        "Example: [cyan]spindoctor install-tools --tool "
        "refresh-favorites,refresh-recently-played --apply[/cyan]"
    )
    sys.exit(2)


def _install_tools_pclauncher_ini(bat_path: Path) -> str:
    """PCLauncher INI body that runs *bat_path* directly.

    The wheel-refresh helpers are plain .bat files that run and exit — they
    have no persistent window for PCLauncher to monitor.  These placeholder
    per-game INIs use the [Settings] / ApplicationPath= format; the actual
    launch config (with Application= in [game_name] sections) lives in the
    system-level Toolkit.ini written by write_toolkit_module_ini.
    """
    from .rocketlauncher import pclauncher_settings_text
    return pclauncher_settings_text(bat_path)


def _startup_settings_file(helper) -> "tuple[str, str, str]":
    """A startup *helper*'s settings file name, the text install-tools
    writes when there is none, and the section its settings are in."""
    if helper.key == "hyperspin-watchdog":
        from .hyperspin_watchdog import DEFAULT_SETTINGS_TEXT, SECTION, SETTINGS_FILE
    else:
        from .idle_tour import DEFAULT_SETTINGS_TEXT, SECTION, SETTINGS_FILE
    return SETTINGS_FILE, DEFAULT_SETTINGS_TEXT, SECTION


#: Why each startup helper needs ``[AttractMode]`` and ``[LEDBlinky]``
#: ``Active=true`` in HyperSpin's Settings.ini.
_STARTUP_NEEDS = {
    "idle-tour": (
        ("AttractMode", "the tour only changes wheels while HyperSpin's own idle mode runs"),
        ("LEDBlinky", "the tour reads every selection and idle spin from HyperSpin's "
                      "LEDBlinky calls in its log.txt"),
    ),
    "hyperspin-watchdog": (
        ("AttractMode", "the watchdog restarts HyperSpin right after one of its idle spins, and "
                        "takes a quiet log for a dead screen only while idle mode runs (without "
                        "it, only ForceAtPercent restarts HyperSpin)"),
        ("LEDBlinky", "the watchdog sees HyperSpin's idle spins as LEDBlinky calls in its log.txt"),
    ),
}


def _warn_startup_needs(config, helper) -> None:
    """Warn about the HyperSpin settings *helper* needs that are off."""
    from .idle_tour import hyperspin_setting, single_mode

    for section, why in _STARTUP_NEEDS.get(helper.key, ()):
        value = hyperspin_setting(config.hyperspin_dir, section, "Active")
        if value.strip().lower() != "true":
            err_console.print(
                f"[yellow]warning:[/yellow] HyperSpin's Settings\\Settings.ini has "
                f"[{section}] Active={escape(value) or '(not set)'}: {why}. Set it to true "
                "with HyperSpin closed (HyperSpin rewrites the file when it exits).",
                highlight=False,
            )
    if helper.key == "idle-tour":
        single = single_mode(config.hyperspin_dir)
        if single:
            err_console.print(f"[yellow]warning:[/yellow] {escape(single)}, so the tour presses "
                              "nothing.", highlight=False)
    if helper.key == "hyperspin-watchdog" and config.hyperspin_dir:
        from .hyperspin_watchdog import read_exe_header

        header = read_exe_header(Path(config.hyperspin_dir) / "HyperSpin.exe")
        if header is not None and header.is_32bit and not header.large_address_aware:
            console.print("[dim]HyperSpin.exe can use 2 GB of memory: "
                          "spindoctor toolkit hyperspin-4gb --apply lets it use 4 GB, so it lasts "
                          "about twice as long between restarts.[/dim]", highlight=False)


def _set_start_wait(settings: Path, section: str, minutes: float) -> bool:
    """Set how long the startup helper that reads *settings* waits after the
    intro; False when it already does."""
    from ._text import read_editable_text, write_windows_text
    from .startup_wait import set_minutes_text

    text = read_editable_text(settings)
    new = set_minutes_text(text, section, minutes)
    if new == text:
        return False
    write_windows_text(settings, new)
    return True


def _install_startup_helpers(config, out: Path, helpers, apply_changes: bool,
                             after_intro_minutes: Optional[float] = None) -> None:
    """Start each of *helpers* (already written to *out*) with HyperSpin.

    Writes each helper's settings file when there is none, and
    *after_intro_minutes* (when given) into it (with --apply),
    warns about the HyperSpin settings it needs, and adds the ``.bat`` to the
    ``[Startup]`` list of HyperSpin's Startup Script (only with --apply,
    after a backup).
    Exits 1 when --apply can't add it, or the list can't be changed safely.
    """
    from . import startup_script as ss
    from ._text import read_windows_text_with_encoding
    from ._utils import atomic_write_bytes
    from .idle_tour import other_tours
    from .startup_wait import SETTING_KEY, minutes_text

    # The Startup Script runs it from this folder, so never a relative one.
    out = out.resolve()
    for helper in helpers:
        name, default_text, section = _startup_settings_file(helper)
        settings = out / name
        if settings.is_file():
            console.print(f"[dim]kept the settings already there: {escape(str(settings))}[/dim]")
        elif not apply_changes:
            console.print(f"[yellow]would write[/yellow] [cyan]{escape(str(settings))}[/cyan]")
        else:
            atomic_write_bytes(settings, default_text.encode("utf-8"))
            console.print(f"[green]+[/green] wrote [cyan]{escape(str(settings))}[/cyan]")
        if after_intro_minutes is not None:
            said = f"{SETTING_KEY}={minutes_text(after_intro_minutes)} in {name}"
            if not apply_changes:
                console.print(f"[yellow]would set[/yellow] {escape(said)}", highlight=False)
            elif _set_start_wait(settings, section, after_intro_minutes):
                console.print(f"[green]+[/green] set {escape(said)}", highlight=False)
        _warn_startup_needs(config, helper)
    script = ss.find(config.hyperspin_dir)
    # A dry run carries each helper's preview into the next one's, so two
    # helpers show the two entry numbers they would get.
    previewed: Optional[str] = None
    for helper in helpers:
        bat = out / f"{helper.name}.bat"
        if script.path is None:
            err_console.print(
                f"[yellow]{helper.name} isn't started with HyperSpin yet:[/yellow] "
                f"{escape(script.problem)}. Have your startup program run {escape(str(bat))} "
                "(hidden) each time HyperSpin starts.", highlight=False,
            )
            if apply_changes:
                sys.exit(1)
            continue
        where = escape(str(script.path))
        current, encoding = read_windows_text_with_encoding(script.path)
        if encoding in ("utf-8", "cp1252") and not str(out).isascii():
            # No BOM: the Startup Script reads it as ANSI, so a UTF-8 path would arrive garbled.
            err_console.print(
                f"[red]Not added to {where}:[/red] the folder {escape(str(out))} has characters "
                "the Startup Script would read wrongly. Use --output-dir with a folder whose "
                "path is plain ASCII.", highlight=False)
            sys.exit(1)
        if previewed is not None:
            current = previewed
        items = ss.entries(current.lstrip("﻿"))
        for other in (other_tours(items, bat.name) if helper.key == "idle-tour" else ()):
            err_console.print(
                f"[yellow]warning:[/yellow] {where} also starts {escape(other)}, another idle "
                "tour: two tours press keys over each other. Take one of them out.",
                highlight=False)
        try:
            text, number, action = ss.add(current.lstrip("﻿"), bat.name, str(out))
        except ss.StartupScriptError as exc:
            err_console.print(f"[red]Not added to {where}:[/red] {escape(str(exc))}", highlight=False)
            sys.exit(1)
        keys = escape(f"Program_To_Run_Target_{number}={bat.name}, "
                      f"Program_To_Run_Working_Dir_{number}={out}, "
                      f"Program_To_Run_MaxMinHide_{number}=Hide")
        if action == "unchanged":
            console.print(f"[dim]{escape(script.path.name)} already starts {bat.name} "
                          f"([Startup] entry {number}).[/dim]", highlight=False)
            continue
        if not apply_changes:
            console.print(
                f"[yellow bold][DRY RUN][/yellow bold] Would "
                f"{'add' if action == 'added' else 'update'} [Startup] entry "
                f"{number} in {where}: {keys}. Re-run with [cyan]--apply[/cyan] to change it.",
                highlight=False,
            )
            previewed = text
            continue
        saved = ss.backup(script.path, config)
        ss.write(script.path, text)
        console.print(
            f"[green]+[/green] {action} [Startup] entry {number} in {where}: {keys}"
            + (f" (backup: {escape(saved.name)})" if saved else ""), highlight=False,
        )
        console.print(
            f"[dim]{helper.name} starts the next time HyperSpin does. It needs no [Exit] "
            "entry: it quits by itself once HyperSpin has closed.[/dim]"
        )


def _uninstall_startup_helpers(config, helpers, apply_changes: bool) -> None:
    """Take *helpers* out of the Startup Script's ``[Startup]`` list; the later
    entries are numbered down so the list keeps no gap."""
    from . import startup_script as ss

    script = ss.find(config.hyperspin_dir)
    if script.path is None:
        return
    for helper in helpers:
        text, removed = ss.remove(read_editable_text(script.path), f"{helper.name}.bat")
        if not removed:
            continue
        numbers = ", ".join(str(n) for n in removed)
        where = escape(str(script.path))
        if not apply_changes:
            console.print(f"[yellow]?[/yellow] would remove [Startup] entry {numbers} "
                          f"({helper.name}.bat) from {where}, numbering the later "
                          "entries down", highlight=False)
            continue
        saved = ss.backup(script.path, config)
        ss.write(script.path, text)
        console.print(f"[green]–[/green] removed [Startup] entry {numbers} ({helper.name}.bat) "
                      f"from {where}" + (f" (backup: {escape(saved.name)})" if saved else ""),
                      highlight=False)


@cli.command("theme-scan")
@_single_system_option("--system", "-s", default=None,
              help="Restrict to one system's Special A/B buckets. "
                   "Without this, also includes universal Frontend art.")
@click.option("--keyword", "-k", default=None,
              help="Case-insensitive filename substring. Pass 'xbox' to "
                   "find every file that mentions xbox, etc.")
@click.option("--output", "-o", type=click.Path(dir_okay=False), default=None,
              help="Write the asset list as CSV. Without this, prints a "
                   "rich table to stdout.")
def theme_scan(system, keyword, output):
    """Inventory HyperSpin frontend overlay art (Special A/B + Frontend).

    \b
    Walks <hyperspin>/Media/Frontend/Images/ and every per-system
    <hyperspin>/Media/<system>/Images/{Special A,Special B}/ — these
    are the folders where the "controller hint" glyphs at the bottom
    of the HyperSpin frontend usually live, configured via HyperHQ →
    Special A/B.

    \b
    Examples:
      spindoctor theme-scan
      spindoctor theme-scan --system MAME
      spindoctor theme-scan --keyword xbox
      spindoctor theme-scan --output D:\\theme_audit.csv

    \b
    Read-only — does not modify anything. To replace the files this
    finds with a community theme pack, use `spindoctor theme-apply`
    (writes a reversible manifest).

    \b
    Note: if your bottom-of-screen glyphs are baked into a Flash .swf
    inside <hyperspin>/Media/Main Menu/Themes/default.zip, this
    command won't see them — SWFs need a Flash authoring tool to
    edit. SpinDoctor flags that case at the bottom of the report.
    """
    from . import themes

    config = _checked_cfg()

    assets = themes.scan_frontend_art(config)
    assets = themes.filter_assets(assets, system=system, keyword=keyword)

    if output:
        out_path = Path(output)
        with _open_report(out_path) as fh:
            w = csv.writer(fh)
            w.writerow(("path", "scope", "bucket", "kind", "size_bytes",
                        "modified"))
            for a in assets:
                w.writerow((str(a.path), a.scope, a.bucket, a.kind,
                            a.size_bytes, a.modified.isoformat()))
        console.print(
            f"[green]✓[/green] Wrote {len(assets)} row(s) to "
            f"[cyan]{out_path}[/cyan]"
        )
        return

    if not assets:
        console.print(
            "[yellow]No overlay PNG/JPG/etc. files found.[/yellow]\n"
            "Either there's no frontend art on disk, or your filters "
            "matched nothing. Try removing --system / --keyword."
        )
        if themes.has_swf_themes(config):
            console.print(
                "\n[dim]Heads-up:[/dim] your Main Menu folder contains "
                ".swf / .zip theme files — those embed glyph art that "
                "SpinDoctor can't edit. Open them in a SWF authoring "
                "tool, or replace with a non-Flash community theme."
            )
        return

    tbl = Table(box=box.SIMPLE, show_header=True,
                title=f"Frontend overlay art — {len(assets)} file(s)")
    tbl.add_column("Scope", style="cyan")
    tbl.add_column("Bucket", style="dim")
    tbl.add_column("File")
    tbl.add_column("Kind", justify="right")
    tbl.add_column("Size", justify="right")
    tbl.add_column("Modified", style="dim")
    for a in assets:
        tbl.add_row(
            a.scope, a.bucket, a.path.name, a.kind,
            f"{a.size_bytes:,} B",
            a.modified.strftime("%Y-%m-%d %H:%M"),
        )
    console.print(tbl)
    console.print(
        "\n[dim]Tip:[/dim] pass [cyan]--keyword <STRING>[/cyan] to "
        "narrow the list (e.g. 'xbox', 'arcade', 'controller'). "
        "Replace any of these with a community pack via "
        "[cyan]spindoctor theme-apply[/cyan]."
    )
    if themes.has_swf_themes(config):
        console.print(
            "\n[dim]Heads-up:[/dim] your Main Menu folder also contains "
            ".swf / .zip theme files — those embed glyph art that "
            "SpinDoctor can't edit on top of what's listed above."
        )


@cli.command("theme-apply")
@click.argument("source_dir", type=click.Path(file_okay=False), required=False)
@click.option("--target", default=None,
              help="Narrow the swap pool: 'all' (default), 'frontend' "
                   "(only Media/Frontend/Images), or a system name "
                   "(only that system's Special A/B folders).")
@click.option("--systems", default=None,
              help="Comma-separated list of system names to target "
                   "(e.g. 'MAME,Sega Naomi'). Targets those systems' "
                   "Special A/B folders. Overrides --target for the "
                   "system-name filter when both are given.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the swap. Without this flag, prints the "
                   "planned swaps as a dry-run table.")
@click.option("--undo", "undo_path", default=None,
              help="Reverse a previous run. Pass 'latest' to reverse "
                   "the most recent theme-apply run that isn't undone yet, "
                   "or a path under ~/.spindoctor/themes/. A picture you "
                   "changed since stays, and is listed.")
@click.option("--revert-system", "revert_system", default=None,
              help="Revert only one system from a previous run. "
                   "Pair with --undo to pick the manifest (defaults to "
                   "latest). Example: --revert-system 'Sega Naomi' "
                   "--undo latest")
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List existing theme-apply manifests on disk and exit.")
@click.option("--verbose", is_flag=True,
              help="Print source → destination path for each file swapped.")
def theme_apply(source_dir, target, systems, apply_changes, undo_path,
                revert_system, list_manifests_flag, verbose):
    """Replace HyperSpin frontend overlay art from a community pack.

    \b
    Walks SOURCE_DIR for every PNG/JPG/etc., looks up each filename in
    the cabinet's frontend art (Media/Frontend/Images +
    Media/<system>/Images/{Special A,Special B}), and copies the
    source over each match. Every overwritten file is backed up under
    ~/.spindoctor/themes/theme-apply-<timestamp>/backup/ so the run
    can be reversed.

    \b
    Examples:
      # Preview what a 'PS Buttons' pack would replace
      spindoctor theme-apply C:\\Packs\\PS-Buttons

      # Commit the swap
      spindoctor theme-apply C:\\Packs\\PS-Buttons --apply

      # Only replace files in the universal Frontend bucket
      spindoctor theme-apply C:\\Packs\\PS-Buttons --target frontend --apply

      # Apply to multiple systems at once
      spindoctor theme-apply C:\\Packs\\PS-Buttons --systems "MAME,Sega Naomi" --apply

      # Reverse the most recent run
      spindoctor theme-apply --undo latest

      # Reverse only one system from the most recent run
      spindoctor theme-apply --undo latest --revert-system "Sega Naomi"

      # List previous runs
      spindoctor theme-apply --list-manifests
    """
    from . import themes

    config = _cfg()

    if list_manifests_flag:
        manifests = themes.list_manifests()
        if not manifests:
            console.print(
                f"[yellow]No theme-apply manifests under {themes.THEMES_DIR}.[/yellow]"
            )
            return
        for m in manifests:
            try:
                data = json.loads(m.read_text(encoding="utf-8"))
                count = len(data.get("swaps", []))
            except (OSError, ValueError):
                count = "?"
            console.print(f"[cyan]{m}[/cyan]  ({count} swap(s)"
                          f"{', undone' if themes.is_undone(m) else ''})")
        return

    if undo_path or revert_system:
        raw_path = undo_path or "latest"
        if raw_path == "latest":
            manifest = themes.find_latest_manifest()
            if manifest is None:
                err_console.print(
                    "[red]No theme-apply run to undo.[/red]"
                )
                sys.exit(1)
        else:
            manifest = Path(raw_path).expanduser()
            if not manifest.exists():
                err_console.print(f"[red]Manifest not found:[/red] {manifest}")
                sys.exit(1)

        _check_undo_record(manifest, "swaps", "target", "backup")
        if themes.is_undone(manifest):
            console.print(f"[yellow]This run was already undone:[/yellow] {escape(str(manifest))}\n"
                          "Nothing was changed.")
            return

        if revert_system:
            in_run = themes.list_systems_in_manifest(manifest)
            revert_system = next((s for s in in_run if s.casefold() == revert_system.casefold()), revert_system)
            if revert_system not in in_run:
                err_console.print(f"[red]This run changed nothing of {escape(revert_system)}.[/red] "
                                  f"It changed files of: {escape(', '.join(in_run))}")
                sys.exit(1)
            undo_result = themes.undo_plan_system(manifest, revert_system)
            console.print(
                f"[green]✓[/green] Restored {undo_result['restored']} file(s) for "
                f"[cyan]{revert_system}[/cyan] from [cyan]{manifest}[/cyan]"
            )
        else:
            undo_result = themes.undo_plan(manifest)
            console.print(
                f"[green]✓[/green] Restored {undo_result['restored']} file(s) from "
                f"[cyan]{manifest}[/cyan]"
            )
        for line in undo_result.get("notes", []):
            console.print(f"  [yellow]{escape(line)}[/yellow]")
        for err in undo_result.get("errors", []):
            console.print(f"[red]WARNING:[/red] {err}")
        if undo_result.get("errors"):
            sys.exit(1)
        return

    if not source_dir:
        err_console.print(
            "[red]SOURCE_DIR is required (unless using --undo, "
            "--revert-system, or --list-manifests).[/red]"
        )
        sys.exit(1)

    _check_config(config)
    src = Path(source_dir).expanduser()
    if not src.exists():
        err_console.print(f"[red]Source folder not found:[/red] {src}")
        sys.exit(1)

    systems_list = [s.strip() for s in systems.split(",") if s.strip()] if systems else None
    named = systems_list or ([target] if target and target.lower() != "all" else [])
    unknown = themes.scopes_without_art(config, named)
    if unknown:
        err_console.print(f"[yellow]Left out, as the cabinet has no Special A or Special B pictures "
                          f"under this name:[/yellow] {escape(', '.join(unknown))}. Check the spelling.")
        _mark_failed()
    plans = themes.plan_apply(config, src, target=target, systems=systems_list)
    if not plans:
        console.print(
            "[yellow]No filename matches between the source pack and "
            "your cabinet's frontend art.[/yellow] Either the pack is "
            "for a different HyperSpin layout, or the filenames don't "
            "line up. Run [cyan]spindoctor theme-scan[/cyan] to see "
            "what your cabinet actually has."
        )
        return

    console.print(Panel(f" theme-apply ← {src} ", style="bold blue"))
    if systems_list:
        console.print(f"Systems filter: [cyan]{', '.join(systems_list)}[/cyan]")
    tbl = Table(box=box.SIMPLE, title=f"{len(plans)} swap(s)")
    tbl.add_column("Source", style="yellow")
    tbl.add_column("→")
    tbl.add_column("Target", style="green")
    tbl.add_column("Scope", style="cyan")
    tbl.add_column("Bucket", style="dim")
    for p in plans:
        tbl.add_row(p.source.name, "→", str(p.target),
                    p.target_scope, p.target_bucket)
    console.print(tbl)

    if not apply_changes:
        console.print(
            "\n[yellow]Dry-run.[/yellow] Re-run with [cyan]--apply[/cyan] "
            "to commit. Every overwritten file is backed up under "
            "~/.spindoctor/themes/ — reversible via [cyan]theme-apply "
            "--undo latest[/cyan]."
        )
        return

    result = themes.apply_plan(plans)
    if verbose:
        skipped_targets = {tgt for tgt, _ in result.skipped}
        for p in plans:
            if p.target not in skipped_targets:
                console.print(f"  [green]·[/green] {p.source}\n     → {p.target}")
    msg_parts = [f"{result.swapped} swapped"]
    if result.skipped:
        msg_parts.append(f"{len(result.skipped)} skipped")
        _mark_failed()
    console.print(f"\n[green]✓[/green] {', '.join(msg_parts)}.")
    for skipped, why in result.skipped:
        console.print(f"  [red]not replaced:[/red] {escape(str(skipped))}: {escape(why)}")
    if result.manifest_path:
        console.print(
            f"  Manifest: [cyan]{result.manifest_path}[/cyan]\n"
            f"  Run [cyan]spindoctor theme-apply --undo {result.manifest_path}[/cyan] "
            "to revert."
        )


@cli.command("theme-pack-create")
@click.argument("output_dir", type=click.Path(file_okay=False))
@click.option("--target", default=None,
              help="Narrow which art to snapshot: 'all' (default), "
                   "'frontend' (only Media/Frontend/Images), or a "
                   "system name (only that system's Special A/B).")
def theme_pack_create(output_dir, target):
    """Snapshot the cabinet's current frontend art into a community-pack tree.

    \b
    Copies every file from Media/Frontend/Images/ and per-system
    Special A / Special B folders into OUTPUT_DIR/<scope>/<bucket>/,
    preserving original filenames. The resulting folder can be passed
    straight to theme-apply to re-apply the same art on another
    cabinet, back up before a swap, or migrate alongside the library.

    \b
    Examples:
      # Back up all current art before applying a new pack
      spindoctor theme-pack-create D:\\Packs\\MyCurrentArt

      # Only snapshot the universal Frontend bucket
      spindoctor theme-pack-create D:\\Packs\\FrontendOnly --target frontend

      # Only snapshot MAME's Special A/B
      spindoctor theme-pack-create D:\\Packs\\MAME-only --target "MAME"
    """
    from . import themes

    config = _checked_cfg()

    out = Path(output_dir).expanduser()
    console.print(Panel(f" theme-pack-create → {out} ", style="bold blue"))
    if target:
        console.print(f"Target scope: [cyan]{target}[/cyan]")

    result = themes.create_pack(config, out, target=target)

    if not result.files_copied and not result.skipped:
        console.print(
            "[yellow]No frontend art found.[/yellow] "
            "Run [cyan]spindoctor theme-scan[/cyan] to see what your "
            "cabinet has."
        )
        return

    from .backup import format_bytes
    console.print(
        f"[green]✓[/green] {result.files_copied} file(s) copied "
        f"({format_bytes(result.bytes_copied)}) → [cyan]{out}[/cyan]"
    )
    for path, err in result.skipped:
        console.print(f"  [red]✗[/red] {path.name}: {err}")
    if result.skipped:
        console.print(f"  [yellow]{len(result.skipped)} file(s) skipped.[/yellow]")
        _mark_failed()


@cli.command("theme-fill")
@_single_system_option("--system", "-s", default=None,
              help="HyperSpin system name (e.g. 'MAME', 'SNES'). "
                   "Mutually exclusive with --all.")
@click.option("--all", "all_systems", is_flag=True,
              help="Scan every system in Main Menu.xml and show a per-console "
                   "summary of missing themes.")
@click.option("--default", "default_theme", is_flag=True,
              help="Fill the console-level Themes/default.zip instead of a "
                   "per-game zip. Installs one blank fallback theme for the "
                   "whole system when default.zip is absent.")
@click.option("--screen", "screen_size", default=None, metavar="WIDTHxHEIGHT",
              callback=lambda _ctx, _param, value: _parse_screen_size(value),
              help="The screen HyperSpin is shown on, to size each video "
                   "box for (e.g. 1920x1080). Default: [Resolution] Width "
                   "and Height in HyperSpin's Settings\\Settings.ini.")
@click.option("--refit", is_flag=True,
              help="Also update the plain themes an earlier theme-fill "
                   "wrote: the video box to their video's shape, and "
                   "the timing and layer older builds gave it. Other "
                   "themes are never touched.")
@click.option("--apply", is_flag=True,
              help="Write the blank theme zips. Without this flag the "
                   "command lists what would be installed (dry-run).")
@click.option("--verbose", "-v", is_flag=True,
              help="With --all, also print the per-game table for each "
                   "system. Otherwise print the full destination path for "
                   "each theme zip installed or that would be installed.")
def theme_fill(system, all_systems, default_theme, screen_size, refit, apply, verbose):
    """Install a blank theme zip for every game that has a video but no theme.

    \b
    Walks Media/<SYSTEM>/Video/ and for each video file that has no matching
    Media/<SYSTEM>/Themes/<game>.zip writes the bundled theme_blank.zip
    (background image + video) into place.  Existing theme zips are never
    overwritten.

    \b
    HyperSpin stretches a theme's 1024x768 canvas to the screen, so each
    theme's video box is sized to its video's shape on the screen: the
    largest box of that shape, centered, with forceaspect="both".  A 4:3
    video on a 16:9 screen plays 4:3 with dark sides, not a third too wide.
    A frame at a TV's or monitor's own pixel grid (320x224, 320x200,
    512x448, 720x480) counts as 4:3, except on handheld wheels.  The
    screen is HyperSpin's [Resolution] (or --screen); when it isn't known,
    or a video's size can't be read (AVI, MKV), the box fills the canvas.
    --refit updates plain themes an earlier theme-fill wrote: the box's size,
    and the video's timing and layer from builds up to 4.0.0.

    \b
    With --default the command instead fills the console-level
    Media/<SYSTEM>/Themes/default.zip — HyperSpin's fallback theme for any
    game in the system without a theme of its own — writing one blank zip per
    console rather than one per game, its box the shape most of the wheel's
    videos and stills share. An existing default.zip is left alone.

    \b
    Without --apply the command is a dry-run: it lists what would be installed
    but writes nothing.  With --all it scans every system in Main Menu.xml and
    prints a per-console summary so you can see which consoles are missing
    themes at a glance.

    \b
    Examples:
      spindoctor theme-fill --system MAME
      spindoctor theme-fill --system "SNES" --apply
      spindoctor theme-fill --all
      spindoctor theme-fill --all --apply
      spindoctor theme-fill --system MAME --default --apply
      spindoctor theme-fill --all --default --apply
      spindoctor theme-fill --all --verbose
      spindoctor theme-fill --system "Main Menu" --refit --apply
      spindoctor theme-fill --system Casino --default --screen 1920x1080
    """
    from pathlib import Path
    from .rocketlauncher import (
        _read_main_menu_systems,
        fill_default_theme,
        fill_missing_themes,
    )
    from .video_box import screen_size as hyperspin_screen, shape_text

    if not system and not all_systems:
        console.print("[red]Provide --system SYSTEM or --all.[/red]")
        raise SystemExit(1)
    if system and all_systems:
        console.print("[red]--system and --all are mutually exclusive.[/red]")
        raise SystemExit(1)

    config = _checked_cfg()
    hs_dir = getattr(config, "hyperspin_dir", None)
    if not hs_dir:
        console.print("[red]hyperspin_dir is not set.[/red] Run: spindoctor config set hyperspin_dir <PATH>")
        raise SystemExit(1)
    hs_path = Path(hs_dir)

    screen = screen_size or hyperspin_screen(hs_path)
    if screen:
        source = "--screen" if screen_size else "HyperSpin's Settings.ini, \\[Resolution]"
        console.print(f"Video boxes: each video's own shape on the {screen[0]}x{screen[1]} screen ({source}).")
    else:
        console.print("[yellow]Screen size unknown[/yellow] (no \\[Resolution] Width / Height in HyperSpin's "
                      "Settings\\Settings.ini): video boxes fill the whole canvas, so videos of another "
                      "shape than the screen play out of shape. Pass [cyan]--screen WIDTHxHEIGHT[/cyan].")

    _STATUS_COLOR = {"installed": "green", "dry_run": "cyan", "skipped": "dim", "no_asset": "red",
                      "not_a_game": "yellow", "refitted": "green", "dry_run_refit": "cyan"}

    def _not_games(results: dict[str, str]) -> str:
        n = sum(1 for s in results.values() if s == "not_a_game")
        return f", {n} video(s) of no game on the wheel left out" if n else ""

    def _refits(results: dict[str, str]) -> str:
        n = sum(1 for s in results.values() if s in ("refitted", "dry_run_refit"))
        return f", {n} {'updated' if apply else 'would be updated'}" if n else ""

    def _box_text(box) -> str:
        if box is None:
            return "the whole canvas" + (" (size not read)" if screen else "")
        return (f"{shape_text(box.shape)} box {box.w:g}x{box.h:g}"
                + (" (the whole canvas)" if box.whole else ""))

    def _box_counts(results: dict[str, str], boxes: dict) -> str:
        written = [g for g, s in results.items() if s in ("installed", "dry_run", "refitted", "dry_run_refit")]
        if not written:
            return ""
        counts: dict[str, int] = {}
        for game in written:
            box = boxes.get(game)
            key = shape_text(box.shape) if box else "size not read (whole canvas)"
            counts[key] = counts.get(key, 0) + 1
        return "; video boxes: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))

    # ── Console-level default.zip mode ────────────────────────────────────────
    if default_theme:
        _DEFAULT_MSG = {
            "installed": "[green]installed[/green]",
            "dry_run":   "[cyan]would install[/cyan]",
            "refitted":  "[green]blank theme updated[/green]",
            "dry_run_refit": "[cyan]would update its blank theme[/cyan]",
            "skipped":   "[dim]already present[/dim]",
            "no_asset":  "[red]theme_blank.zip missing from package[/red]",
        }

        def _default_line(status: str, box) -> str:
            line = _DEFAULT_MSG.get(status, status)
            if status in ("installed", "dry_run", "refitted", "dry_run_refit"):
                if box is not None:
                    line += f", {_box_text(box)} (the usual shape of {box.read} video(s) or still(s) read)"
                else:
                    line += ", the whole canvas" + (" (no video or still read)" if screen else "")
            return line

        if all_systems:
            mm_path = hs_path / "Databases" / "Main Menu" / "Main Menu.xml"
            systems = _read_main_menu_systems(mm_path)
            if not systems:
                console.print(f"[yellow]No systems found in[/yellow] [cyan]{mm_path}[/cyan]")
                return
            installed_n = would_n = skipped_n = refit_n = 0
            for sys_name in systems:
                boxes: dict = {}
                status = fill_default_theme(hs_path, sys_name, dry_run=not apply, screen=screen, refit=refit,
                                            boxes=boxes)
                console.print(f"  [bold]{sys_name}[/bold]: {_default_line(status, boxes.get('default'))}")
                if verbose:
                    dest = hs_path / "Media" / sys_name / "Themes" / "default.zip"
                    console.print(f"      [dim]{dest}[/dim]")
                installed_n += status == "installed"
                would_n     += status == "dry_run"
                skipped_n   += status == "skipped"
                refit_n     += status in ("refitted", "dry_run_refit")
            refit_text = f", {refit_n} {'updated' if apply else 'would be updated'}" if refit_n else ""
            console.print()
            if apply:
                console.print(
                    f"[green]✓[/green] Default theme: {installed_n} installed, "
                    f"{skipped_n} already present{refit_text}."
                )
            else:
                console.print(
                    f"[dim]Dry-run:[/dim] {would_n} default theme(s) would be installed "
                    f"across {len(systems)} system(s){refit_text}. Pass [cyan]--apply[/cyan] to write."
                )
            return

        # Single system
        boxes = {}
        status = fill_default_theme(hs_path, system, dry_run=not apply, screen=screen, refit=refit, boxes=boxes)
        console.print(f"[bold]{system}[/bold] default.zip: {_default_line(status, boxes.get('default'))}")
        if verbose:
            dest = hs_path / "Media" / system / "Themes" / "default.zip"
            console.print(f"  [dim]{dest}[/dim]")
        if status in ("dry_run", "dry_run_refit"):
            console.print("Pass [cyan]--apply[/cyan] to write.")
        return

    def _run_one(sys_name: str, boxes: dict) -> dict[str, str]:
        return fill_missing_themes(hs_path, sys_name, dry_run=not apply, screen=screen, refit=refit, boxes=boxes)

    def _print_system(sys_name: str, results: dict[str, str], boxes: dict) -> None:
        would_install = sum(1 for s in results.values() if s == "dry_run")
        installed_n = sum(1 for s in results.values() if s == "installed")
        skipped_n = sum(1 for s in results.values() if s == "skipped")
        if not results:
            console.print(f"  [dim]{sys_name}[/dim] — no videos found")
            return
        if apply:
            console.print(f"  [bold]{sys_name}[/bold]: {installed_n} installed, {skipped_n} already present"
                          f"{_refits(results)}{_not_games(results)}{_box_counts(results, boxes)}")
        else:
            console.print(
                f"  [bold]{sys_name}[/bold]: {would_install} would install, {skipped_n} already present"
                f"{_refits(results)}{_not_games(results)}{_box_counts(results, boxes)}"
            )
        if verbose:
            for game, status in sorted(results.items()):
                color = _STATUS_COLOR.get(status, "white")
                box = f", {_box_text(boxes.get(game))}" if game in boxes else ""
                console.print(f"      [dim]·[/dim] {game}: [{color}]{status}[/{color}]{box}")

    if all_systems:
        mm_path = hs_path / "Databases" / "Main Menu" / "Main Menu.xml"
        systems = _read_main_menu_systems(mm_path)
        if not systems:
            console.print(f"[yellow]No systems found in[/yellow] [cyan]{mm_path}[/cyan]")
            return
        total_installed = total_would = total_skipped = total_refit = 0
        for sys_name in systems:
            boxes = {}
            results = _run_one(sys_name, boxes)
            _print_system(sys_name, results, boxes)
            total_installed += sum(1 for s in results.values() if s == "installed")
            total_would     += sum(1 for s in results.values() if s == "dry_run")
            total_skipped   += sum(1 for s in results.values() if s == "skipped")
            total_refit     += sum(1 for s in results.values() if s in ("refitted", "dry_run_refit"))
        refit_text = f", {total_refit} {'updated' if apply else 'would be updated'}" if total_refit else ""
        console.print()
        if apply:
            console.print(f"[green]✓[/green] Total: {total_installed} installed, {total_skipped} already present"
                          f"{refit_text}.")
        else:
            console.print(
                f"[dim]Dry-run:[/dim] {total_would} would install across {len(systems)} system(s){refit_text}. "
                f"Pass [cyan]--apply[/cyan] to write."
            )
        return

    # Single system
    boxes = {}
    results = _run_one(system, boxes)
    if not results:
        folder = f"Media\\{system}\\Video"
        console.print(
            f"[yellow]No video files found[/yellow] in "
            f"[cyan]{escape(folder)}[/cyan] — nothing to do."
        )
        return

    tbl = Table(show_header=True, header_style="bold")
    tbl.add_column("Game")
    tbl.add_column("Status")
    tbl.add_column("Video box")
    for game, status in sorted(results.items()):
        color = _STATUS_COLOR.get(status, "white")
        box = _box_text(boxes.get(game)) if status in ("installed", "dry_run", "refitted", "dry_run_refit") else ""
        tbl.add_row(game, f"[{color}]{status}[/{color}]", box)
    console.print(tbl)
    if verbose:
        for game in sorted(results):
            dest = hs_path / "Media" / system / "Themes" / f"{game}.zip"
            console.print(f"  [dim]{dest}[/dim]")

    installed_n = sum(1 for s in results.values() if s == "installed")
    would_install = sum(1 for s in results.values() if s == "dry_run")
    skipped_n = sum(1 for s in results.values() if s == "skipped")
    if apply:
        console.print(f"\n[green]✓[/green] {installed_n} theme(s) installed, {skipped_n} already present"
                      f"{_refits(results)}{_not_games(results)}{_box_counts(results, boxes)}.")
    else:
        console.print(
            f"\n[dim]Dry-run:[/dim] {would_install} theme(s) would be installed, "
            f"{skipped_n} already present{_refits(results)}{_not_games(results)}{_box_counts(results, boxes)}. "
            f"Pass [cyan]--apply[/cyan] to write."
        )


def _parse_screen_size(value: "Optional[str]") -> "Optional[tuple[int, int]]":
    """``--screen WIDTHxHEIGHT`` as ``(width, height)``; None when not given.
    A usage error (exit 2) for anything else."""
    if value is None:
        return None
    m = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*(\d{2,5})\s*", value)
    if not m or not int(m.group(1)) or not int(m.group(2)):
        raise click.BadParameter(f"{value!r} isn't WIDTHxHEIGHT, e.g. 1920x1080", param_hint="'--screen'")
    return int(m.group(1)), int(m.group(2))


def _resolve_tools_output_dir(add_to_system: str, rl_dir: "Path") -> "Path":
    """Return the directory where install-tools should write bat + ini files.

    When the system already has a folder-layout
    ``Settings/<system>/Emulators.ini``, PCLauncher uses the ``Rom_Path``
    declared there to locate per-game INIs.  To avoid the
    "You have not set up … in RocketLauncherUI yet" error, bat + ini files
    must land in a directory that PCLauncher already searches — which means
    the first ``Rom_Path`` entry in the existing INI.

    Resolution order
    ----------------
    1. First pipe-separated entry in ``Rom_Path`` from
       ``Settings/<system>/Emulators.ini`` (folder-layout); relative paths
       are resolved relative to *rl_dir*.
    2. ``<rl_dir>/Modules/PCLauncher/<system>`` — the fallback used when
       SpinDoctor created the system from scratch (no pre-existing INI).
    """
    from .toolkit_status import wheel_folder

    return wheel_folder(add_to_system, rl_dir)


@cli.command("install-tools")
@click.option("--tool", "tools", multiple=True, metavar="NAME",
              help="Helper to write, by name (e.g. refresh-all or "
                   "\"Refresh All\"). Repeat it, or separate names with "
                   "commas. Required: run without it to see the list. "
                   "Helpers you don't pick are left as they are.")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Directory to write .bat helpers. Defaults to "
                   "<rocketlauncher_dir>/Modules/HyperLaunch/Tools/spindoctor "
                   "when --add-to-system is unset, or to the first Rom_Path "
                   "entry in Settings/<system>/Emulators.ini when it is set "
                   "(falls back to Modules/PCLauncher/<system> for new "
                   "systems with no pre-existing INI).")
@click.option("--add-to-system", "add_to_system", default=None,
              help="HyperSpin system whose database should gain wheel "
                   "entries for these helpers. Use this to expose the "
                   "refresh helpers as 'games' inside a Tools / Toolkit "
                   "wheel you can navigate to from the cabinet. The "
                   "system's database XML must already exist; existing "
                   "entries with the same name are overwritten.")
@click.option("--after-intro-minutes", type=click.FloatRange(0, 1440), default=None,
              help="For idle-tour and hyperspin-watchdog: start this many minutes "
                   "after HyperSpin's intro video ends or is skipped (0 = as soon "
                   "as it has). Saved as StartAfterIntroMinutes in their settings "
                   "files; without it, a new file gets 2 and an existing one keeps "
                   "its value.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the helpers, and for --add-to-system the wheel "
                   "entries, and for idle-tour and hyperspin-watchdog the "
                   "Startup Script entry (default: preview, nothing written).")
def install_tools(tools, output_dir, add_to_system, after_intro_minutes, apply_changes):
    """Install the HyperSpin helpers you pick with --tool, one by one.

    \b
    Each helper is a .bat file that HyperSpin's Tools menu can call:

      \b
      • refresh-favorites       → spindoctor-fav rebuild --apply
      • refresh-recently-played → spindoctor-recent rebuild --apply
      • refresh-most-played     → spindoctor-stats build-wheel --apply
      • refresh-all             → fav + recent + most-played
      • shut-down-cabinet       → spindoctor toolkit shutdown
      • restart-cabinet         → spindoctor toolkit restart
      • exit-to-windows         → spindoctor toolkit exit-to-windows
      • restart-button-lights   → spindoctor toolkit restart-button-lights
      • set-windows-resolution  → spindoctor toolkit set-resolution
      • idle-tour               → spindoctor toolkit idle-tour (starts with HyperSpin)
      • hyperspin-watchdog      → spindoctor toolkit hyperspin-watchdog (starts with HyperSpin)

    \b
    idle-tour and hyperspin-watchdog aren't for a menu or a wheel: they run
    beside HyperSpin. With --apply each is added to the [Startup] list of
    HyperSpin's Startup Script (the Startup Program HyperSpin's Settings.ini
    names), after a backup, and its settings file is written next to it if
    there is none. They load once HyperSpin's intro video has been over for
    --after-intro-minutes (2 by default), so they never make it stutter.

    Drop them into HyperSpin's Tools folder (or point HyperSpin at the
    output directory) so users can refresh the wheels from the cabinet
    without dropping to a console. Only the helpers you pick are written;
    ones an earlier run installed stay as they are (remove them with
    uninstall-tools --tool).

    \b
    With --add-to-system, also adds matching <game> entries to the named
    system's database XML and writes per-game PCLauncher INIs alongside
    the bats. The system shows up on a wheel inside HyperSpin (commonly
    a 'Toolkit' or 'Tools' wheel) and each helper appears as a 'game'
    you can launch like any other.

    \b
    A .bat (or, on a wheel, a PCLauncher setup) of the same name that isn't
    SpinDoctor's is never replaced: the command then stops and writes nothing.

    \b
    Previews by default; pass --apply to write.

    \b
    Examples:
      spindoctor install-tools --tool refresh-all --apply
      spindoctor install-tools --tool refresh-favorites,refresh-recently-played --apply
      spindoctor install-tools --tool refresh-all --add-to-system Toolkit --apply
      spindoctor install-tools --tool idle-tour --apply
      spindoctor install-tools --tool hyperspin-watchdog --apply
    """
    from . import toolkit_helpers as th
    from ._utils import atomic_write_bytes
    from .toolkit_status import not_own

    picked = _picked_helpers(tools, required=True)
    startup = [h for h in picked if h.startup]
    if add_to_system and startup:
        err_console.print(
            f"[red]{', '.join(h.name for h in startup)} can't be a wheel entry:[/red] it runs "
            "beside HyperSpin, started with it by the Startup Script. Install it without "
            "--add-to-system (add --apply to add it to the Startup Script)."
        )
        sys.exit(2)
    if after_intro_minutes is not None and not startup:
        err_console.print("[red]--after-intro-minutes is for the helpers that start with "
                          "HyperSpin:[/red] " + ", ".join(h.key for h in th.STARTUP_HELPERS))
        sys.exit(2)
    config = _cfg()
    module_ini: Optional[Path] = None

    def _stop_if_taken() -> None:
        taken = not_own((h.name for h in picked), [out], module_ini)
        if taken:
            err_console.print("[red]Nothing was written: these aren't SpinDoctor's, and would be replaced.[/red]")
            for name, path in taken.items():
                err_console.print(f"  {name}: {escape(str(path))}")
            err_console.print("Rename or move them first, or leave those helpers out of --tool.")
            sys.exit(1)

    if add_to_system:
        # Wheel-integration mode: bats live next to the per-game INIs
        # that PCLauncher uses, so a single output_dir keeps related
        # files together and HyperSpin picks them up without further
        # path config.
        if not config.rocketlauncher_dir:
            err_console.print(
                "[red]rocketlauncher_dir is not set.[/red] Configure it "
                "in the Setup tab (or `spindoctor config set "
                "rocketlauncher_dir …`) before using --add-to-system."
            )
            sys.exit(1)
        if not config.hyperspin_dir:
            err_console.print(
                "[red]hyperspin_dir is not set.[/red] --add-to-system "
                "needs it to find the target system's database XML."
            )
            sys.exit(1)
        if output_dir:
            out = Path(output_dir)
        else:
            out = _resolve_tools_output_dir(
                add_to_system, Path(config.rocketlauncher_dir)
            )
        db_path = config.databases_dir / add_to_system / f"{add_to_system}.xml"
        if not db_path.exists():
            err_console.print(
                f"[red]Database not found:[/red] {db_path}\n"
                f"Create the system first (e.g. via [cyan]spindoctor add-system "
                f"\"{add_to_system}\"[/cyan]) before adding tool entries to it."
            )
            sys.exit(1)
        module_ini = Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher" / f"{add_to_system}.ini"
        _stop_if_taken()
        if not apply_changes:
            # A preview writes nothing, the .bat files included: older
            # versions left them in the wheel's folder with no wheel entry
            # to run them.
            names = [h.name for h in picked]
            console.print(
                "[yellow bold][DRY RUN][/yellow bold] Nothing written. "
                "Re-run with [cyan]--apply[/cyan] to install."
            )
            console.print(
                f"Would write {len(names)} helper(s) to [cyan]{out}[/cyan]: "
                + ", ".join(f"{n}.bat" for n in names)
            )
            console.print(
                f"Would add {len(names)} entry(ies) to "
                f"[cyan]{db_path.name}[/cyan]: "
                + ", ".join(f"[bold]{n}[/bold]" for n in names)
                + ", with wheel art and videos where the wheel has none"
            )
            return
    elif output_dir:
        out = Path(output_dir)
    elif config.rocketlauncher_dir:
        out = (Path(config.rocketlauncher_dir) / "Modules" / "HyperLaunch"
               / "Tools" / "spindoctor")
    else:
        err_console.print(
            "[red]No --output-dir and rocketlauncher_dir is unset.[/red]"
        )
        sys.exit(1)
    if not add_to_system:
        _stop_if_taken()
    # Helpers the picked ones took over go with this install, unless the name is somebody else's.
    stale = th.replaced_by(h.name for h in picked)
    others = not_own(stale, [out], module_ini)
    stale = [name for name in stale if name not in others]

    if not apply_changes and not add_to_system:
        # Like every other cabinet writer, a preview writes nothing.
        bats = list(_make_install_tools_bats(picked))
        console.print(
            "[yellow bold][DRY RUN][/yellow bold] Nothing written. "
            "Re-run with [cyan]--apply[/cyan] to install."
        )
        console.print(
            f"Would write {len(bats)} helper(s) to [cyan]{out}[/cyan]: " + ", ".join(bats)
        )
        for _stale_stem in stale:
            for _suffix in (".bat", ".ini"):
                if (out / f"{_stale_stem}{_suffix}").is_file():
                    console.print(f"[yellow]would remove[/yellow] stale {_stale_stem}{_suffix}")
        if startup:
            _install_startup_helpers(config, out, startup, apply_changes, after_intro_minutes)
        return
    out.mkdir(parents=True, exist_ok=True)
    if output_dir and not add_to_system:
        _remember_tools_menu_dir(config, os.path.abspath(out))

    written_bats: list[Path] = []
    for name, body in _make_install_tools_bats(picked).items():
        path = out / name
        # The bodies already end lines with \r\n: write bytes, so Windows
        # text mode doesn't turn them into \r\r\n.
        atomic_write_bytes(path, body.encode("utf-8"))
        written_bats.append(path)
    console.print(
        f"[green]+[/green] wrote {len(written_bats)} helper(s) to "
        f"[cyan]{out}[/cyan]: " + ", ".join(p.name for p in written_bats)
    )

    # Other helpers are left working until their replacement is installed.
    for _stale_stem in stale:
        for _suffix in (".bat", ".ini"):
            _stale_path = out / f"{_stale_stem}{_suffix}"
            if _stale_path.is_file():
                try:
                    _stale_path.unlink()
                    console.print(
                        f"[yellow]-[/yellow] removed stale {_stale_path.name}"
                    )
                except OSError as _exc:
                    err_console.print(
                        f"[yellow]warning:[/yellow] could not remove "
                        f"{_stale_path.name}: {_exc}"
                    )

    if not add_to_system:
        if len(startup) < len(picked):
            console.print(
                "[dim]Add[/dim] [cyan]" + str(out) + "[/cyan] [dim]to "
                "HyperSpin's Tools folder, or register the .bat files in "
                "HyperHQ → Tools.[/dim]"
            )
        if any(p.stem == "Refresh All" for p in written_bats):
            console.print(
                "[dim]Run on boot:[/dim] turn on the refresh at Windows login on the GUI's "
                "Custom Wheels page, or with [cyan]spindoctor autorefresh schedule --apply[/cyan]. "
                "Or schedule the generated [cyan]Refresh All.bat[/cyan] yourself in Windows Task "
                "Scheduler (trigger: 'At log on')."
            )
        if startup:
            _install_startup_helpers(config, out, startup, apply_changes, after_intro_minutes)
        return

    # ── --add-to-system path (with --apply, checked above): also add wheel
    # entries + per-game INIs ─────────────────────────────────────────────────
    db = HyperspinDatabase(add_to_system, db_path)
    db.load()
    added_entries: list[str] = []
    for bat_path in written_bats:
        # Wheel name = bat filename without the .bat suffix. HyperSpin
        # treats the <game name="..."/> attribute as the rom key, so
        # this is what PCLauncher will look up "<name>.ini" by.
        entry_name = bat_path.stem
        db.upsert_game(GameEntry(
            name=entry_name,
            description=entry_name,
            manufacturer="SpinDoctor",
            year="",
            genre="Tools",
            players="1",
            enabled="Yes",
        ))
        added_entries.append(entry_name)

        # Per-game PCLauncher INI sitting next to the bat. PCLauncher
        # looks under <rocketlauncher>/Modules/PCLauncher/<system>/
        # for "<rom>.ini", so when the bats live there the INIs can be
        # written alongside without a second path lookup.
        ini_path = bat_path.with_suffix(".ini")
        ini_path.write_text(
            _install_tools_pclauncher_ini(bat_path), encoding="utf-8"
        )

    # Remove wheel entries for helpers taken over by the picked helpers.
    removed_db: list[str] = []
    for _stale_stem in stale:
        if _stale_stem in db.games():
            db.remove_game(_stale_stem)
            removed_db.append(_stale_stem)

    _bak_dir = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
    db.save(backup_dir=_bak_dir, tmp_dir=config.effective_atomic_tmp_dir)
    console.print(
        f"[green]+[/green] added {len(added_entries)} entry(ies) to "
        f"[cyan]{db_path}[/cyan]: "
        + ", ".join(f"[bold]{n}[/bold]" for n in added_entries)
    )

    # Wheel art for the entries, from SpinDoctor's bundled logos; art that's
    # already there (the wheel's own) is kept.
    from .rocketlauncher import install_toolkit_wheel_art, remove_toolkit_wheel_art
    for h in th.merged_into(h.name for h in picked):
        if h.name in removed_db:
            remove_toolkit_wheel_art(Path(config.hyperspin_dir), add_to_system, h, apply=True)
    art = [install_toolkit_wheel_art(Path(config.hyperspin_dir), add_to_system, h) for h in picked]
    new_art = [p for p, status in art if status == "installed"]
    kept_art = [p for p, status in art if status == "skipped"]
    if new_art:
        console.print(
            f"[green]+[/green] added wheel art for {len(new_art)} entry(ies) → "
            f"[cyan]{new_art[0].parent}[/cyan]"
        )
    if kept_art:
        console.print(
            f"[dim]kept the wheel art already there for {len(kept_art)} entry(ies): "
            + ", ".join(p.stem for p in kept_art) + "[/dim]"
        )

    # Their videos, and the main menu's for a wheel named Toolkit: same rules.
    from .rocketlauncher import install_toolkit_menu_video, install_toolkit_video
    videos = [install_toolkit_video(Path(config.hyperspin_dir), add_to_system, h) for h in picked]
    new_videos = [p for p, status in videos if status == "installed"]
    kept_videos = [p for p, status in videos if status == "skipped"]
    if new_videos:
        console.print(
            f"[green]+[/green] added videos for {len(new_videos)} entry(ies) → "
            f"[cyan]{new_videos[0].parent}[/cyan]"
        )
    if kept_videos:
        console.print(
            f"[dim]kept the video or still already there for {len(kept_videos)} entry(ies): "
            + ", ".join(p.stem for p in kept_videos) + "[/dim]"
        )
    menu_video, menu_status = install_toolkit_menu_video(Path(config.hyperspin_dir), add_to_system)
    if menu_status == "installed":
        console.print(f"[green]+[/green] added the main menu video → [cyan]{menu_video}[/cyan]")
    elif menu_status == "skipped":
        console.print(f"[dim]kept the main menu video or still already there for {add_to_system}[/dim]")

    # Write the PCLauncher module INI (Modules/PCLauncher/<system>.ini).
    # PCLauncher.ahk reads *this* file to look up [<game>] sections containing
    # Application=, FadeTitle=, etc.  Without it PCLauncher errors:
    # "You have not set up <game> in RocketLauncherUI yet, so PCLauncher does
    # not know what exe, FadeTitle, and/or SteamID to watch for."
    # The per-game placeholder .ini files in the Rom_Path are only used by
    # RocketLauncher for ROM discovery; they are not read by PCLauncher.ahk.
    rl_dir = Path(config.rocketlauncher_dir)
    from .rocketlauncher import write_toolkit_module_ini
    tool_entries = [(bat_path.stem, bat_path) for bat_path in written_bats]
    write_toolkit_module_ini(add_to_system, tool_entries, rl_dir)
    console.print(
        f"[green]+[/green] wrote PCLauncher module INI → "
        f"[cyan]{module_ini}[/cyan]"
    )

    # Write the RocketLauncher system INI only when the system has not been
    # configured already.  For existing systems (e.g. a user-maintained
    # Toolkit wheel), the Emulators.ini is already correct — overwriting it
    # replaces the user's [ROMS] section / Rom_Path / custom emulators with
    # SpinDoctor's synthetic defaults, which breaks all non-SpinDoctor entries
    # and causes "No Default_Emulator found" or "wrong extension" errors.
    emulators_ini = rl_dir / "Settings" / add_to_system / "Emulators.ini"
    flat_ini = rl_dir / "Settings" / f"{add_to_system}.ini"
    if emulators_ini.exists() or flat_ini.exists():
        console.print(
            f"[dim]RocketLauncher settings for[/dim] [cyan]{add_to_system}[/cyan] "
            "[dim]already exist — not overwritten.[/dim]"
        )
        if emulators_ini.exists():
            console.print(
                f"[dim]  existing:[/dim] [cyan]{emulators_ini}[/cyan]\n"
                f"[dim]  helper files written to its Rom_Path →[/dim] "
                f"[cyan]{out}[/cyan]"
            )
    else:
        from .rocketlauncher import generate_synthetic_system_ini
        sys_ini = generate_synthetic_system_ini(add_to_system, rl_dir)
        console.print(
            f"[green]+[/green] wrote RocketLauncher system INI → "
            f"[cyan]{sys_ini}[/cyan]"
        )
    console.print(
        f"[dim]Make sure[/dim] [cyan]{add_to_system}[/cyan] [dim]is on "
        "the Main Menu — run[/dim] "
        f"[cyan]spindoctor mainmenu add \"{add_to_system}\" --apply[/cyan]"
        "[dim] if it isn't.[/dim]"
    )


# ─── uninstall-tools ──────────────────────────────────────────────────────────

def _remember_tools_menu_dir(config, folder: str) -> None:
    """Keep the folder a Tools-menu install used, for `uninstall-tools` and the GUI."""
    if config.tools_menu_dir != folder:
        config.tools_menu_dir = folder
        save_config(config)


@cli.command("uninstall-tools")
@click.option("--tool", "tools", multiple=True, metavar="NAME",
              help="Remove only this helper (same names as install-tools "
                   "--tool; repeat it or separate names with commas). "
                   "Without it, every SpinDoctor helper is removed.")
@click.option("--add-to-system", "add_to_system", default=None,
              help="HyperSpin system whose PCLauncher folder and database "
                   "XML should be cleaned. Mirrors the --add-to-system flag "
                   "of install-tools: pass the same system name you used "
                   "when installing (e.g. 'Toolkit'). Without this flag, "
                   "the command removes bats from the Tools-menu folders "
                   "instead.")
@click.option("--output-dir", type=click.Path(), default=None,
              help="The folder you gave install-tools --output-dir. Without "
                   "it, the default folder and the custom one install-tools "
                   "used last are cleaned.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually remove the files and database entries. "
                   "Without this flag the command shows a dry-run preview "
                   "of what would be removed.")
def uninstall_tools(tools, add_to_system, output_dir, apply_changes):
    """Remove SpinDoctor tool helpers installed by install-tools.

    \b
    Reverses `spindoctor install-tools [--add-to-system <NAME>]`.
    Dry-run by default — pass --apply to actually delete. With --tool,
    only those helpers are removed and the others stay.

    \b
    Without --add-to-system:
      Shows (or removes with --apply) every SpinDoctor-written .bat from
      the default output directory
      (<rocketlauncher_dir>/Modules/HyperLaunch/Tools/spindoctor) and from
      the --output-dir install-tools used last, or only from --output-dir
      when you pass it. For idle-tour and hyperspin-watchdog, also the
      settings file and the [Startup] entry in HyperSpin's Startup Script (later entries are
      numbered down).

    \b
    With --add-to-system <SYSTEM>:
      • Removes the .bat and .ini files from the directory PCLauncher is
        configured to search (first Rom_Path entry in Settings/<SYSTEM>/
        Emulators.ini if it exists, otherwise Modules/PCLauncher/<SYSTEM>).
        Also checks the legacy Modules/PCLauncher/<SYSTEM> path so files
        written by older versions of install-tools are cleaned up too.
      • Removes SpinDoctor-written sections from the PCLauncher module INI
        (Modules/PCLauncher/<SYSTEM>.ini).  Non-SpinDoctor sections are
        preserved.  If no sections remain the file is deleted entirely.
      • Deletes the matching <game> entries from the system's database
        XML (<hyperspin_dir>/Databases/<SYSTEM>/<SYSTEM>.xml).
      Only files / entries that exist are touched; missing ones are silently
      skipped.

    \b
    A .bat or .ini of the same name that SpinDoctor didn't write is left
    alone, along with its wheel entry.

    \b
    Examples:
      spindoctor uninstall-tools --add-to-system Toolkit
      spindoctor uninstall-tools --add-to-system Toolkit --apply
      spindoctor uninstall-tools --tool refresh-most-played --apply
      spindoctor uninstall-tools --apply
    """
    from . import toolkit_helpers as th
    from .toolkit_status import is_own_file, not_own

    picked = _picked_helpers(tools, required=False)
    # Remove the picked helpers and those they took over, in stable order.
    stems = ([h.name for h in picked]
             + [h.name for h in th.merged_into(h.name for h in picked)] if picked
             else [h.name for h in th.HELPERS] + list(th.MERGED))
    config = _cfg()
    verb = "removed" if apply_changes else "would remove"

    def _leave_others(names: "list[str]", folders: "list[Path]", module_ini: Optional[Path] = None) -> "list[str]":
        others = not_own(names, folders, module_ini)
        for name, path in others.items():
            console.print(f"[dim]left alone, not SpinDoctor's: {name} ({escape(str(path))})[/dim]")
        return [name for name in names if name not in others]

    if add_to_system:
        # ── Wheel-integration mode: mirror of install-tools --add-to-system ───
        if not config.rocketlauncher_dir:
            err_console.print(
                "[red]rocketlauncher_dir is not set.[/red] Configure it "
                "in the Setup tab (or `spindoctor config set "
                "rocketlauncher_dir …`) before using --add-to-system."
            )
            sys.exit(1)
        if not config.hyperspin_dir:
            err_console.print(
                "[red]hyperspin_dir is not set.[/red] --add-to-system "
                "needs it to find the target system's database XML."
            )
            sys.exit(1)

        rl_dir = Path(config.rocketlauncher_dir)
        detected_out = _resolve_tools_output_dir(add_to_system, rl_dir)
        default_out = rl_dir / "Modules" / "PCLauncher" / add_to_system
        # Search both the detected Rom_Path directory (where the current
        # install-tools writes) and the legacy default (Modules/PCLauncher/
        # <system>), so files written by older versions of install-tools are
        # also removed.  dict.fromkeys preserves order and deduplicates when
        # both resolve to the same path.
        search_dirs: list[Path] = list(dict.fromkeys(
            [*([Path(output_dir)] if output_dir else []), detected_out, default_out]))

        # ── Collect candidate files; delete only when --apply ─────────────────
        pending_files: list[Path] = []
        for search_dir in search_dirs:
            for stem in stems:
                for suffix in (".bat", ".ini"):
                    p = search_dir / (stem + suffix)
                    if p.exists() and is_own_file(p):
                        pending_files.append(p)
        module_ini = rl_dir / "Modules" / "PCLauncher" / f"{add_to_system}.ini"
        stems = _leave_others(stems, search_dirs, module_ini)

        if pending_files:
            console.print(
                f"[{'green' if apply_changes else 'yellow'}]"
                f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                f"{verb} {len(pending_files)} file(s):"
            )
            for p in pending_files:
                console.print(f"  [dim]{p}[/dim]")
            if apply_changes:
                for p in pending_files:
                    p.unlink()
        else:
            dirs_str = " and ".join(f"[cyan]{d}[/cyan]" for d in search_dirs)
            console.print(
                f"[yellow]No SpinDoctor helper files found under[/yellow] "
                f"{dirs_str} — nothing to delete."
            )

        # ── Clean up PCLauncher module INI sections ───────────────────────────
        from .rocketlauncher import strip_toolkit_sections
        if module_ini.exists():
            content, found_sections = strip_toolkit_sections(
                read_editable_text(module_ini), stems,
            )
            if found_sections:
                console.print(
                    f"[{'green' if apply_changes else 'yellow'}]"
                    f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                    f"{verb} SpinDoctor sections from PCLauncher module INI "
                    f"[cyan]{module_ini}[/cyan]: "
                    + ", ".join(f"[bold]{n}[/bold]" for n in found_sections)
                )
                if apply_changes:
                    if content.strip():
                        write_windows_text(module_ini, content)
                    else:
                        module_ini.unlink()
            else:
                console.print(
                    f"[dim]No SpinDoctor sections found in[/dim] "
                    f"[cyan]{module_ini}[/cyan] — nothing to remove from module INI."
                )

        # ── Collect DB entries; remove only when --apply ──────────────────────
        db_path = (config.databases_dir / add_to_system / f"{add_to_system}.xml")
        if not db_path.exists():
            console.print(
                f"[dim]Database not found:[/dim] [cyan]{db_path}[/cyan] — "
                "skipping XML cleanup."
            )
        else:
            db = HyperspinDatabase(add_to_system, db_path)
            db.load()
            present_entries = [s for s in stems if db.get(s)]
            if present_entries:
                console.print(
                    f"[{'green' if apply_changes else 'yellow'}]"
                    f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                    f"{verb} {len(present_entries)} database entry(ies) "
                    f"from [cyan]{db_path}[/cyan]: "
                    + ", ".join(f"[bold]{n}[/bold]" for n in present_entries)
                )
                if apply_changes:
                    for stem in present_entries:
                        db.remove_game(stem)
                    _bak_dir = (Path(config.backup_dir)
                                if getattr(config, "backup_dir", "") else None)
                    db.save(backup_dir=_bak_dir,
                            tmp_dir=config.effective_atomic_tmp_dir)
                # Their wheel art, if it's still SpinDoctor's own logo.
                from .rocketlauncher import remove_toolkit_wheel_art
                art = [remove_toolkit_wheel_art(Path(config.hyperspin_dir), add_to_system, h,
                                                apply=apply_changes)
                       for h in (*th.HELPERS, *th.merged_into(th.MERGED.values()))
                       if h.name in present_entries]
                art = [p for p in art if p is not None]
                if art:
                    console.print(
                        f"[{'green' if apply_changes else 'yellow'}]"
                        f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                        f"{verb} SpinDoctor's wheel art for {len(art)} entry(ies) from "
                        f"[cyan]{art[0].parent}[/cyan]"
                    )
                # Their videos too, and the main menu's once no helper is left.
                from .rocketlauncher import remove_toolkit_menu_video, remove_toolkit_video
                own = (*th.HELPERS, *th.merged_into(th.MERGED.values()))
                videos = [remove_toolkit_video(Path(config.hyperspin_dir), add_to_system, h,
                                               apply=apply_changes)
                          for h in own if h.name in present_entries]
                if not any(h.name not in present_entries and db.get(h.name) for h in own):
                    videos.append(remove_toolkit_menu_video(
                        Path(config.hyperspin_dir), add_to_system, apply=apply_changes))
                videos = [p for p in videos if p is not None]
                if videos:
                    console.print(
                        f"[{'green' if apply_changes else 'yellow'}]"
                        f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                        f"{verb} {len(videos)} of SpinDoctor's video(s): "
                        + ", ".join(f"[cyan]{p}[/cyan]" for p in videos)
                    )
            else:
                console.print(
                    f"[dim]No SpinDoctor entries found in[/dim] "
                    f"[cyan]{db_path}[/cyan] — nothing to remove."
                )

    else:
        # ── Default mode: mirror of install-tools without --add-to-system ─────
        from .startup_script import helper_bat
        from .toolkit_status import tools_menu_folder

        remembered = config.tools_menu_dir
        candidates = ([Path(output_dir)] if output_dir
                      else [p for p in (tools_menu_folder(config), Path(remembered) if remembered else None) if p])
        if not candidates:
            err_console.print(
                "[red]No --add-to-system and rocketlauncher_dir is unset.[/red] "
                "Either pass --add-to-system <SYSTEM> or configure "
                "rocketlauncher_dir."
            )
            sys.exit(1)
        # A startup helper may be in any folder: its Startup Script entry says which.
        for helper in (h for h in th.STARTUP_HELPERS if h.name in stems):
            bat = helper_bat(config, f"{helper.name}.bat")
            if bat is not None and is_own_file(bat):
                candidates.append(bat.parent)
        unique: "dict[str, Path]" = {}
        for folder in candidates:
            unique.setdefault(os.path.normcase(os.path.abspath(folder)), folder)
        folders = list(unique.values())

        stems = _leave_others(stems, folders)
        startup = [h for h in th.STARTUP_HELPERS if h.name in stems]
        found = False
        for out in folders:
            pending_files = [p for p in (out / f"{stem}.bat" for stem in stems) if p.exists()]
            if pending_files:
                found = True
                console.print(
                    f"[{'green' if apply_changes else 'yellow'}]"
                    f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                    f"{verb} {len(pending_files)} helper(s) from [cyan]{out}[/cyan]:"
                )
                for p in pending_files:
                    console.print(f"  [dim]{p.name}[/dim]")
                if apply_changes:
                    for p in pending_files:
                        p.unlink()
            # The startup helpers also have a settings file and a Startup Script entry.
            for helper in startup:
                settings = out / _startup_settings_file(helper)[0]
                if settings.is_file():
                    console.print(
                        f"[{'green' if apply_changes else 'yellow'}]"
                        f"{'–' if apply_changes else '?'}[/{'green' if apply_changes else 'yellow'}] "
                        f"{verb} [dim]{settings.name}[/dim]"
                    )
                    if apply_changes:
                        settings.unlink()
        if not found:
            console.print(
                "[yellow]No SpinDoctor helper files found under[/yellow] "
                + " and ".join(f"[cyan]{f}[/cyan]" for f in folders) + " — nothing to delete."
            )
        if apply_changes and remembered and not any(
                is_own_file(Path(remembered) / f"{name}.bat") for name in th.ALL_NAMES):
            _remember_tools_menu_dir(config, "")
        if startup:
            _uninstall_startup_helpers(config, startup, apply_changes)

    if not apply_changes:
        console.print(
            "\n[dim]Dry-run — nothing was removed. "
            "Re-run with [cyan]--apply[/cyan] to delete.[/dim]"
        )


# ─── toolkit ──────────────────────────────────────────────────────────────────

@cli.group("toolkit")
def toolkit_group():
    """Cabinet helpers for a Toolkit wheel or HyperSpin's Tools menu.

    \b
    These are what the helpers `install-tools --tool` writes run; for example
      spindoctor install-tools --tool shut-down-cabinet --add-to-system Toolkit --apply
    puts Shut Down Cabinet on a Toolkit wheel, and
      spindoctor install-tools --tool idle-tour --apply
    starts the idle tour with HyperSpin (hyperspin-watchdog the same way).
    Windows only. Each run is logged to ~/.spindoctor/toolkit.log.
    """


_COUNTDOWN_OPTION = click.option(
    "--seconds", type=click.IntRange(0, 60), default=5, show_default=True,
    help="Length of the countdown Esc cancels; 0 skips it.",
)


def _run_toolkit_power(mode: str, seconds: int) -> None:
    if sys.platform != "win32":
        err_console.print(f"[red]spindoctor toolkit {mode} runs on Windows only.[/red]")
        sys.exit(1)
    from . import cabinet_power

    sys.exit(cabinet_power.run(mode, _cfg(), seconds=seconds))


@toolkit_group.command("shutdown")
@_COUNTDOWN_OPTION
def toolkit_shutdown(seconds):
    """Close HyperSpin, then shut Windows down, after a countdown.

    \b
    1. A full-screen "Shutting down in 5 … Press Esc to cancel". Esc (the
       panel's Exit button on most cabinets) cancels and HyperSpin comes back.
    2. HyperSpin is closed the polite way (WM_CLOSE), so it saves its settings
       and runs its exit programs; forced after 3 s.
    3. LEDBlinky is sent its quit (HyperSpin sends it only on its own exit);
       nothing waits for its quit animation.
    4. shutdown /s /f /t 0 at once. If Windows refuses, HyperSpin is started
       again.
    """
    _run_toolkit_power("shutdown", seconds)


@toolkit_group.command("restart")
@_COUNTDOWN_OPTION
def toolkit_restart(seconds):
    """Close HyperSpin, then restart Windows, after a countdown.

    The same sequence as `toolkit shutdown` ("Restarting in 5 … Press Esc to
    cancel", then HyperSpin closes the polite way), ending in
    shutdown /r /f /t 0. If Windows refuses, HyperSpin is started again.
    """
    _run_toolkit_power("restart", seconds)


@toolkit_group.command("exit-to-windows")
@_COUNTDOWN_OPTION
def toolkit_exit_to_windows(seconds):
    """Close HyperSpin and go to the Windows desktop, after a countdown.

    The same countdown and polite close as `toolkit shutdown`, then Explorer
    is restarted: HyperSpin hides the taskbar and shows it again only on its
    own exit, so after an outside close a fresh Explorer brings it back.
    Explorer windows that were open close. Only the countdown takes time:
    LEDBlinky's quit animation finishes while you're on the desktop.
    """
    _run_toolkit_power("exit-to-windows", seconds)


@toolkit_group.command("reset-button-lights")
@click.option("--dll", "dll_path", type=click.Path(dir_okay=False), default=None,
              help="PacDrive32.dll to use. Default: the one in ledblinky_dir.")
@click.option("--no-note", is_flag=True,
              help="Don't show the 3-second note at the top of the screen.")
def toolkit_reset_button_lights(dll_path, no_note):
    """Stop Ultimarc PAC-LED64 boards flashing on their own.

    \b
    Sets every port's flash speed to 0 on every PAC-LED64 board, through
    Ultimarc's PacDrive32.dll (32-bit PowerShell runs it). After a USB
    dropout a board can keep some buttons blinking whatever LEDBlinky plays,
    and LEDBlinky never resets this. Colors and which buttons are lit stay
    with LEDBlinky, which can keep running. Shows a short note at the top of
    the screen without taking the focus from HyperSpin.
    """
    if sys.platform != "win32":
        err_console.print("[red]spindoctor toolkit reset-button-lights runs on Windows only.[/red]")
        sys.exit(1)
    from . import button_lights, cabinet_power

    config = _cfg()
    dll = button_lights.find_dll(config, dll_path)
    if dll is None:
        where = dll_path or (
            f"{config.ledblinky_dir}\\{button_lights.DLL_NAME}" if config.ledblinky_dir
            else "ledblinky_dir (not set)")
        result = button_lights.Result(error=f"{button_lights.DLL_NAME} not found: {where}")
    else:
        result = button_lights.reset(dll)
    for line in result.lines():
        cabinet_power.log_to_file(line)
        (err_console if result.error else console).print(line, markup=False, highlight=False)
    if not no_note:
        from .toolkit_screen import note

        note(result.note)
    sys.exit(1 if result.error else 0)


@toolkit_group.command("restart-button-lights")
@click.option("--no-note", is_flag=True,
              help="Don't show the notes at the top of the screen.")
def toolkit_restart_button_lights(no_note):
    """Restart LEDBlinky, for buttons frozen on one color.

    \b
    LEDBlinky looks for the PAC-LED64 boards once, when it starts. After a
    USB drop-out a board that came back can stay on its last colors while
    the rest of the panel animates, until LEDBlinky starts again. This ends
    LEDBlinky straight away (its quit would play a 20-30 s animation first),
    resets the flash speeds like reset-button-lights, and starts it the way
    HyperSpin does (LEDBlinky.exe 1); the panel lights again from HyperSpin's
    next move. Takes about 5-10 s, with a note at the top of the screen the
    whole time that doesn't take the focus from HyperSpin. The helper runs it
    with spindoctor.exe, which has no window; a console window opened just
    for this command (a helper written by spindoctor-cli.exe with no
    spindoctor.exe beside it) is hidden.
    """
    if sys.platform != "win32":
        err_console.print("[red]spindoctor toolkit restart-button-lights runs on Windows only.[/red]")
        sys.exit(1)
    import threading

    from . import cabinet_power, toolkit_screen

    def out(line: str) -> None:
        cabinet_power.log_to_file(line)
        console.print(line, markup=False, highlight=False)

    # From a helper written by the console EXE, a console window opened in
    # front of HyperSpin for this command: hide it and give HyperSpin the front.
    if cabinet_power.hide_own_console():
        out("restart-button-lights: hid this command's console, HyperSpin brought back: "
            + ("done" if cabinet_power.WindowsOps().activate(cabinet_power.HYPERSPIN) else "not running"))
    config = _cfg()
    done, shown = threading.Event(), None
    if not no_note:
        # Up until LEDBlinky is back; 120 s is past the flash reset's own 60 s limit.
        shown = threading.Thread(target=toolkit_screen.note, args=("Restarting button lights",),
                                 kwargs={"seconds": 120.0, "stop": done}, daemon=True)
        shown.start()
    try:
        ok = cabinet_power.restart_ledblinky(config, log=out)
    finally:
        done.set()
    if shown is not None:
        shown.join()
        toolkit_screen.note("Button lights restarted" if ok else "Button lights did not restart")
    sys.exit(0 if ok else 1)


@toolkit_group.command("set-resolution")
@click.option("--width", type=click.IntRange(320, 16384), default=None,
              help="Width to set. Default: HyperSpin's [Resolution] Width.")
@click.option("--height", type=click.IntRange(200, 16384), default=None,
              help="Height to set. Default: HyperSpin's [Resolution] Height.")
@click.option("--no-note", is_flag=True,
              help="Don't show the 3-second note at the top of the screen.")
def toolkit_set_resolution(width, height, no_note):
    """Put Windows back to HyperSpin's resolution.

    \b
    A game that crashes, or an emulator that doesn't restore the display,
    can leave Windows at its own resolution, and HyperSpin then starts
    stretched or in a corner. This sets the primary display to HyperSpin's
    Settings\\Settings.ini [Resolution] Width x Height (or --width/--height),
    after testing that the display supports it, and saves it so it sticks
    after a restart. Color depth and refresh rate are left to Windows.
    """
    if sys.platform != "win32":
        err_console.print("[red]spindoctor toolkit set-resolution runs on Windows only.[/red]")
        sys.exit(1)
    from . import cabinet_power, display_mode

    if (width is None) != (height is None):
        err_console.print("[red]Pass both --width and --height, or neither.[/red]")
        sys.exit(2)
    if width is None:
        size = display_mode.hyperspin_resolution(_cfg())
        if size is None:
            err_console.print(
                "[red]No resolution to set:[/red] HyperSpin's Settings\\Settings.ini has no "
                "[Resolution] Width and Height (is hyperspin_dir set?). "
                "Pass --width and --height."
            )
            sys.exit(1)
        width, height = size
    outcome = display_mode.set_resolution(width, height)
    cabinet_power.log_to_file(outcome.line())
    (console if outcome.code == 0 else err_console).print(outcome.line(), markup=False, highlight=False)
    if not no_note:
        from .toolkit_screen import note

        note(outcome.note)
    sys.exit(0 if outcome.code == 0 else 1)


@toolkit_group.command("idle-tour")
@click.option("--settings", "settings_path", type=click.Path(dir_okay=False), default=None,
              help="The tour's settings file (install-tools writes \"Idle Tour "
                   "settings.ini\" beside Idle Tour.bat). Default: the built-in settings.")
@click.option("--self-test", is_flag=True,
              help="Show what the tour sees now (HyperSpin's folder, settings and log) "
                   "and press nothing.")
def toolkit_idle_tour(settings_path, self_test):
    """Make HyperSpin's idle mode visit random consoles.

    \b
    Runs beside HyperSpin until it closes; HyperSpin's Startup Script starts
    it (spindoctor install-tools --tool idle-tour --apply). HyperSpin's own
    idle mode (Settings.ini [AttractMode] Active=true) spins only the wheel
    you are on. While it runs, the tour changes wheels (default settings):
      • after 5 games or 5 minutes in a console, whichever first (the first
        game after it opened the console counts), it presses Exit, back to
        the main menu, as the last game's video ends;
      • after 5 consoles or 5 minutes on the main menu it presses Start on
        the console whose video just played, as that video ends (skipped
        consoles count but are never opened).
    Video lengths come from the .mp4 and .flv files; when one can't be read it
    changes right after the next idle spin lands. On a game or console with
    no video, where HyperSpin would wait its whole idle Time, it presses Down
    after 8 seconds (NoVideoSeconds), and so it does on a video that has
    already played in this wheel: the same file under another game's name, or
    the same game again (SkipRepeatVideos), after RepeatSeconds (unset: the
    same 8). Back on the main menu, where HyperSpin shows the console just
    left again, it steps 2 to 4 places on at once (ReturnSpinMin/Max, within
    ReturnSpinMs) to a random console it may open, by Main Menu.xml's order,
    instead of playing that console's video a second time. It knows where HyperSpin is from HyperSpin's
    log.txt, which shows the selections and idle spins only while [LEDBlinky]
    Active=true. It presses only while a video plays with nothing logged since
    it began, or right after an idle spin lands, never presses Exit on the
    main menu (that opens HyperSpin's exit menu), and does nothing while a
    game runs, while HyperSpin isn't in front, or once someone uses a control.
    If nothing has moved for 6 minutes (StallMinutes) and the video is over,
    it presses Down once, so it can't stand still on one item for good.
    A pause with nobody touching a control keeps the console's count and its
    played videos. When HyperSpin reads a joystick itself ([P1 Joystick]
    Enabled=true), which Windows doesn't see, it changes wheels only right
    after an idle spin lands, and presses no Down or Up.
    Change the settings with `spindoctor toolkit idle-tour-settings` or the
    GUI's Cabinet Tools page. Logged to ~/.spindoctor/toolkit.log.
    """
    if sys.platform != "win32":
        err_console.print("[red]spindoctor toolkit idle-tour runs on Windows only.[/red]")
        sys.exit(1)
    from . import idle_tour

    sys.exit(idle_tour.run(
        _cfg(), Path(settings_path) if settings_path else None, self_test=self_test,
        echo=lambda line: console.print(line, markup=False, highlight=False),
    ))


@toolkit_group.command("hyperspin-watchdog")
@click.option("--settings", "settings_path", type=click.Path(dir_okay=False), default=None,
              help="The watchdog's settings file (install-tools writes \"HyperSpin Watchdog "
                   "settings.ini\" beside HyperSpin Watchdog.bat). Default: the installed one, "
                   "else the built-in settings.")
@click.option("--self-test", is_flag=True,
              help="Show what the watchdog sees now (HyperSpin's memory and its limit, its log, "
                   "what it would do) and restart nothing.")
def toolkit_hyperspin_watchdog(settings_path, self_test):
    """Restart HyperSpin at a quiet moment before its memory runs out.

    \b
    HyperSpin is a 32-bit program: it can use 2 GB of memory, or 4 GB once
    HyperSpin.exe is large-address-aware (toolkit hyperspin-4gb). Each
    wheel, theme and video leaves some behind, so after hours of idle mode
    its Flash player runs out, and the screen turns white with a gray "!"
    that no control gets past. Only starting HyperSpin again gives the
    memory back. Runs beside HyperSpin until it closes; HyperSpin's Startup
    Script starts it (spindoctor install-tools --tool hyperspin-watchdog
    --apply). With the default settings:
      • it looks at HyperSpin's memory every 30 minutes, and from the growth
        it has seen looks again at half the time left before 75% of the
        limit, so the looks come closer as that nears (at most every minute);
      • past 75% it restarts HyperSpin right after one of its idle spins
        lands, when nobody is using the controls; past 85% at once;
      • HyperSpin in front, no game, and its log.txt quiet for 15 minutes
        after it reached a wheel: its screen has died, and it is restarted.
    Never while a game runs, during a game test or recording (spindoctor
    test, generate-media record), while HyperSpin isn't the front window, or
    in HyperSpin's first 30 minutes. The restart closes HyperSpin the polite
    way (its exit programs run; its Exit_Action, such as shutdown, doesn't),
    waits for LEDBlinky, and starts it again behind a black cover.
    Restart=0 in the settings only watches. Each look, with the memory, its
    growth per hour and the games since the last look, is logged to
    ~/.spindoctor/toolkit.log.
    """
    if sys.platform != "win32":
        err_console.print("[red]spindoctor toolkit hyperspin-watchdog runs on Windows only.[/red]")
        sys.exit(1)
    from . import hyperspin_watchdog as hw

    config = _cfg()
    path = Path(settings_path) if settings_path else None
    if path is None:
        installed = hw.settings_location(config)
        path = installed if installed is not None and installed.is_file() else None
    sys.exit(hw.run(
        config, path, self_test=self_test,
        echo=lambda line: console.print(line, markup=False, highlight=False),
    ))


@toolkit_group.command("hyperspin-4gb")
@click.option("--exe", "exe_path", type=click.Path(dir_okay=False), default=None,
              help="The HyperSpin.exe to change. Default: the one in hyperspin_dir.")
@click.option("--off", is_flag=True, help="Clear the mark again: back to 2 GB.")
@click.option("--json", "as_json", is_flag=True,
              help="Only print how much memory HyperSpin can use now, as JSON.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Change the file, after a backup (default: show what would change).")
def toolkit_hyperspin_4gb(exe_path, off, as_json, apply_changes):
    """Let HyperSpin use 4 GB of memory instead of 2 GB.

    \b
    HyperSpin 1.5 is a 32-bit program, so 64-bit Windows gives it 2 GB of
    address space unless its EXE says it can take more: one bit in its
    header, "large address aware". With that bit set it gets 4 GB, and the
    white screen with the gray "!" that hours of idle mode end in comes
    about twice as late. Only those two bytes of the header change; the
    file is backed up first (beside it as HyperSpin.<date>.bak, or in
    backup_dir\\HyperSpin), and --off clears the bit again. HyperSpin must
    be closed. It takes effect the next time HyperSpin starts. It delays
    running out rather than preventing it: toolkit hyperspin-watchdog
    restarts HyperSpin before it does.
    """
    import os

    from . import hyperspin_watchdog as hw
    from .startup_script import backup

    config = _cfg()
    exe = Path(exe_path) if exe_path else (
        Path(config.hyperspin_dir) / "HyperSpin.exe" if config.hyperspin_dir else None)
    header = hw.read_exe_header(exe) if exe is not None and exe.is_file() else None
    if as_json:
        memory = None if header is None else 4 if header.large_address_aware or not header.is_32bit else 2
        problem = ("" if header is not None else "hyperspin_dir is not set" if exe is None
                   else "HyperSpin.exe is not a Windows program" if exe.is_file() else f"{exe} is not there")
        click.echo(json.dumps({"exe": str(exe or ""), "memory_gb": memory, "can_change": bool(
            header is not None and header.is_32bit), "problem": problem}, indent=2))
        return
    if exe is None:
        err_console.print("[red]hyperspin_dir is not set.[/red] Set it, or pass --exe.")
        sys.exit(1)
    if not exe.is_file():
        err_console.print(f"[red]Not found:[/red] {escape(str(exe))}", highlight=False)
        sys.exit(1)
    if header is None:
        err_console.print(f"[red]Not a Windows program:[/red] {escape(str(exe))}", highlight=False)
        sys.exit(1)
    if not header.is_32bit:
        console.print(f"{escape(exe.name)} is not a 32-bit program (machine 0x{header.machine:04X}): "
                      "the 2 GB limit doesn't apply to it.", highlight=False)
        return
    want = not off
    now = "4 GB (large-address-aware)" if header.large_address_aware else "2 GB"
    if header.large_address_aware == want:
        console.print(f"{escape(str(exe))} can already use {now}: nothing to change.", highlight=False)
        return
    flag = header.characteristics ^ hw.IMAGE_FILE_LARGE_ADDRESS_AWARE
    change = (f"{'set' if want else 'clear'} the large-address-aware bit (characteristics at offset "
              f"0x{header.offset:X}: 0x{header.characteristics:04X} → 0x{flag:04X}), "
              f"so HyperSpin can use {'4 GB' if want else '2 GB'} instead of {now}")
    if not apply_changes:
        console.print(f"[yellow bold][DRY RUN][/yellow bold] Would {change} in {escape(str(exe))}. "
                      "Re-run with [cyan]--apply[/cyan] to change it.", highlight=False)
        return
    if sys.platform == "win32":
        from . import _win32

        target = os.path.normcase(os.path.abspath(str(exe)))
        for proc in _win32.list_processes():
            if proc.name.lower() == "hyperspin.exe" and os.path.normcase(
                    _win32.process_image_path(proc.pid) or "") == target:
                err_console.print("[red]HyperSpin is running from that file:[/red] close it first.")
                sys.exit(1)
    saved = backup(exe, config)
    try:
        hw.set_large_address_aware(exe, want)
    except (OSError, ValueError) as exc:
        err_console.print(f"[red]Not changed:[/red] {escape(str(exc))}", highlight=False)
        sys.exit(1)
    console.print(f"[green]+[/green] {change[0].upper()}{change[1:]} in {escape(str(exe))}"
                  + (f" (backup: {escape(saved.name)})" if saved else "")
                  + ". It takes effect the next time HyperSpin starts.", highlight=False)
    if want and sys.platform == "win32" and not _windows_is_64bit():
        err_console.print("[yellow]warning:[/yellow] this Windows is 32-bit: there the bit gives "
                          "HyperSpin no more memory.", highlight=False)


def _windows_is_64bit() -> bool:
    import os
    import platform

    return platform.machine().endswith("64") or "PROCESSOR_ARCHITEW6432" in os.environ


def _idle_tour_repeat_seconds(ctx, param, value):
    """``--repeat-seconds``: 0 to 3600, or ``""`` (the same as NoVideoSeconds)."""
    if value is None or not value.strip():
        return value
    try:
        seconds = float(value)
    except ValueError:
        raise click.BadParameter(f"{value!r} is not a number.") from None
    if not 0 <= seconds <= 3600:                 # also refuses nan
        raise click.BadParameter(f"{value} is not in the range 0<=x<=3600.")
    return seconds


@toolkit_group.command("idle-tour-settings")
@click.option("--settings", "settings_path", type=click.Path(dir_okay=False), default=None,
              help="The settings file. Default: \"Idle Tour settings.ini\" beside the Idle "
                   "Tour.bat HyperSpin's Startup Script starts, else in install-tools' folder.")
@click.option("--enabled/--disabled", default=None, help="Switch the tour on or off (Enabled=1 / 0).")
@click.option("--games-per-console", type=click.IntRange(0, 9999), default=None,
              help="Games shown in a console before it goes back to the main menu (0 = no count).")
@click.option("--console-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Minutes in a console before it goes back (0 = no time limit).")
@click.option("--consoles-on-main-menu", type=click.IntRange(0, 9999), default=None,
              help="Consoles shown on the main menu before it opens one (0 = no count).")
@click.option("--main-menu-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Minutes on the main menu before it opens a console (0 = no time limit).")
@click.option("--tour-max-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Tour limit: minutes after which it stops on the main menu, so Windows can turn "
                   "the screen off (0 = never stop, the default).")
@click.option("--no-video-seconds", type=click.FloatRange(0, 3600), default=None,
              help="Seconds on a game or console with no video before it presses Down to the "
                   "next one (0 = wait for HyperSpin's idle Time).")
@click.option("--skip-repeat-videos/--play-repeat-videos", default=None,
              help="Step past a video that has already played in this wheel (the same file "
                   "under another game's name, or the same game again) after the repeat "
                   "seconds, or play every video to its end (SkipRepeatVideos=1 / 0).")
@click.option("--repeat-seconds", default=None, callback=_idle_tour_repeat_seconds, metavar="SECONDS",
              help='Seconds a repeated video shows before the Down, 0 to 3600 (0 = repeats play '
                   'to their end); "" = the same as --no-video-seconds (RepeatSeconds).')
@click.option("--return-spin-min", type=click.IntRange(0, 99), default=None,
              help="Back on the main menu: the fewest places it steps off the console just left "
                   "(at least 1).")
@click.option("--return-spin-max", type=click.IntRange(0, 99), default=None,
              help="Back on the main menu: the most places it steps off the console just left "
                   "(0 = no step: that console's video plays again).")
@click.option("--return-spin-ms", type=click.IntRange(0, 60_000), default=None,
              help="Back on the main menu: milliseconds every step must fit in, from the main "
                   "menu coming back (no new press in the last 800).")
@click.option("--stall-minutes", type=click.FloatRange(0, 1440), default=None,
              help="Safety net: minutes with nothing moving before it presses Down once, so the "
                   "tour can't stand still on one item (0 = off).")
@click.option("--skip", default=None,
              help='Main-menu consoles it never opens, separated by | ("" for none).')
def toolkit_idle_tour_settings(settings_path, enabled, games_per_console, console_minutes,
                               consoles_on_main_menu, main_menu_minutes, tour_max_minutes,
                               no_video_seconds, skip_repeat_videos, repeat_seconds,
                               return_spin_min, return_spin_max, return_spin_ms,
                               stall_minutes, skip):
    """Show or change the idle tour's settings.

    \b
    With no option it shows them. Each option sets one key of the tour's
    settings file ("Idle Tour settings.ini", which install-tools writes beside
    Idle Tour.bat); every other byte of the file stays as it is (comments,
    other keys, encoding and line ends), and a value the file already has
    isn't rewritten. The tour reads them when it starts, which is when
    HyperSpin starts. Whichever comes first changes wheels; 0 switches a
    limit off. For example, one console on the main menu, then 10 games:
      spindoctor toolkit idle-tour-settings --consoles-on-main-menu 1 --games-per-console 10
    """
    from . import idle_tour

    path = Path(settings_path) if settings_path else idle_tour.settings_location(_cfg())
    if path is None:
        err_console.print("[red]No idle tour settings to show:[/red] hyperspin_dir and "
                          "rocketlauncher_dir are not set. Pass --settings.")
        sys.exit(1)
    if not path.is_file():
        err_console.print(
            f"[red]No idle tour settings at[/red] {escape(str(path))}. Install the tour first "
            "(spindoctor install-tools --tool idle-tour --apply), or pass --settings.", highlight=False)
        sys.exit(1)
    changes = {name: value for name, value in (
        ("enabled", enabled), ("games_per_console", games_per_console),
        ("console_minutes", console_minutes), ("consoles_on_main_menu", consoles_on_main_menu),
        ("main_menu_minutes", main_menu_minutes), ("tour_max_minutes", tour_max_minutes),
        ("no_video_seconds", no_video_seconds), ("skip_repeat_videos", skip_repeat_videos),
        ("repeat_seconds", repeat_seconds), ("return_spin_min", return_spin_min),
        ("return_spin_max", return_spin_max), ("return_spin_ms", return_spin_ms),
        ("stall_minutes", stall_minutes),
        ("skip", skip)) if value is not None}
    console.print(f"Idle tour settings: [cyan]{escape(str(path))}[/cyan]", highlight=False)
    if changes:
        try:
            made = idle_tour.change_settings(path, **changes)
        except (OSError, ValueError) as exc:   # UnicodeEncodeError is a ValueError
            err_console.print(f"[red]Not changed:[/red] {escape(str(exc))}", highlight=False)
            sys.exit(1)
        for change in made:
            console.print(f"[green]~[/green] {change.key}: {escape(change.old or '(empty)')} → "
                          f"{escape(change.new or '(empty)')}", highlight=False)
        if made:
            console.print("[dim]The tour reads them the next time HyperSpin starts.[/dim]")
        else:
            console.print("[dim]Nothing to change: the file already has these values.[/dim]")
        return
    settings = idle_tour.read_settings(path)
    for e in idle_tour.EDITABLE:
        value = idle_tour.setting_text(e.kind, getattr(settings, e.field))
        unset = "(empty: as NoVideoSeconds)" if e.kind == "optional seconds" else "(empty)"
        console.print(f"  {e.key:<20} {escape(value) or unset}", highlight=False)


# ─── ignore ───────────────────────────────────────────────────────────────────

@cli.group("ignore")
def ignore_group():
    """Manage per-system and global ignore lists.

    Ignored games are skipped by audit, curate, fetch-meta, fetch-media, and update-db.
    """


def _without_rom_extension(name: str) -> str:
    if Path(name).suffix.lower() in {".zip", ".7z", ".rar", *chain.from_iterable(ROM_EXTENSIONS.values())}:
        return Path(name).stem
    return name


@ignore_group.command("add")
@click.argument("game_name")
@_single_system_option("--system", "-s", default="_global",
              help="System name, or _global for all systems (default: _global).")
def ignore_add(game_name: str, system: str):
    """Add a game to the ignore list.

    GAME_NAME is the name in the wheel, or the ROM's file name.
    """
    config = _cfg()
    game_name = _without_rom_extension(game_name)
    config.add_ignore(game_name, system)
    save_config(config)
    label = "globally" if system == "_global" else f"for [cyan]{system}[/cyan]"
    console.print(f"[green]✓[/green] Ignoring [yellow]{game_name}[/yellow] {label}.")


@ignore_group.command("remove")
@click.argument("game_names", nargs=-1, required=True, metavar="GAME_NAME...")
@_single_system_option("--system", "-s", default="_global",
              help="The list they are on: a system name, or _global (default) for the one of all systems.")
def ignore_remove(game_names: tuple[str, ...], system: str):
    """Remove games from the ignore list.

    GAME_NAME is the name in the wheel, or the ROM's file name.
    """
    config = _cfg()
    for game_name in game_names:
        # An entry can end like a ROM file, so the name as it was given comes first.
        if config.remove_ignore(game_name, system) or config.remove_ignore(_without_rom_extension(game_name), system):
            save_config(config)
            console.print(f"[green]✓[/green] Removed [yellow]{escape(game_name)}[/yellow] from ignore list.")
        else:
            console.print(f"[yellow]{escape(game_name)}[/yellow] not found in ignore list for {escape(system)}.")


@ignore_group.command("list")
@_single_system_option("--system", "-s", default=None,
                       help="Only what applies to this system: its own entries and the global ones.")
def ignore_list(system: Optional[str]):
    """List all ignored games."""
    config = _cfg()
    lists = {name: games for name, games in config.ignore_lists.items()
             if games and (not system or name == "_global" or name.casefold() == system.casefold())}

    if not lists:
        console.print(f"[dim]No games are currently ignored{f' for {escape(system)}' if system else ''}.[/dim]")
        return

    tbl = Table(title="Ignored Games", box=box.ROUNDED)
    tbl.add_column("System")
    tbl.add_column("Game name", style="yellow")

    for sys_name, games in sorted(lists.items()):
        for g in sorted(games):
            label = "[dim]global[/dim]" if sys_name == "_global" else sys_name
            tbl.add_row(label, g)

    console.print(tbl)


@ignore_group.command("clear")
@_single_system_option("--system", "-s", default=None, help="Clear only this system's list.")
@click.confirmation_option(prompt="Clear all ignore entries?")
def ignore_clear(system: Optional[str]):
    """Clear ignore list entries."""
    config = _cfg()
    if system:
        config.ignore_lists.pop(system, None)
    else:
        config.ignore_lists.clear()
    save_config(config)
    console.print(f"[green]✓[/green] Cleared ignore list for {system}." if system
                  else "[green]✓[/green] All ignore lists cleared.")


# ─── cleanup ──────────────────────────────────────────────────────────────────

@cli.group("cleanup")
def cleanup_group():
    """Audit and remove SpinDoctor caches, manifests, and temp files.

    \b
    Subcommands:
      audit        Show how much disk each cache/manifest category uses.
      run          Remove files from selected categories (dry-run by default).
      categories   List every cleanup category and what it covers.

    Caches (match, media, metadata, listxml, preview) rebuild themselves on
    next use. Manifests and `.bak` backups are flagged unsafe — deleting
    them removes recovery and undo options. Use --include-unsafe or pick
    the category explicitly to remove those.
    """


def _cleanup_format_mtime(ts: Optional[float]) -> str:
    if ts is None:
        return "[dim]—[/dim]"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _cleanup_resolve_keys(
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    include_unsafe: bool,
) -> list[str]:
    """Expand --include / --exclude flag values into concrete category keys.

    Special tokens: ``all`` (every category), ``safe`` (safe-by-default
    categories only). ``unsafe`` is rejected — pick the unsafe category by
    name so users opt-in deliberately.
    """
    from .cleanup import CATEGORY_KEYS, SAFE_CATEGORY_KEYS
    safe_keys = SAFE_CATEGORY_KEYS

    chosen: list[str] = []
    for token in include:
        for raw in token.split(","):
            t = raw.strip().lower()
            if not t:
                continue
            if t == "all":
                chosen.extend(CATEGORY_KEYS)
            elif t == "safe":
                chosen.extend(safe_keys)
            elif t in CATEGORY_KEYS:
                chosen.append(t)
            else:
                err_console.print(f"[red]Unknown category:[/red] {t}")
                sys.exit(2)

    excluded: set[str] = set()
    for token in exclude:
        for raw in token.split(","):
            t = raw.strip().lower()
            if t and t in CATEGORY_KEYS:
                excluded.add(t)

    seen: set[str] = set()
    resolved: list[str] = []
    for k in chosen:
        if k in excluded or k in seen:
            continue
        seen.add(k)
        resolved.append(k)

    if not include_unsafe:
        unsafe = set(CATEGORY_KEYS) - set(SAFE_CATEGORY_KEYS)
        # Drop unsafe keys only if they came in via 'all' / 'safe'.
        # Direct opt-in (named in --include) keeps them.
        explicit = set()
        for token in include:
            for raw in token.split(","):
                t = raw.strip().lower()
                if t in CATEGORY_KEYS:
                    explicit.add(t)
        resolved = [k for k in resolved if k not in unsafe or k in explicit]

    return resolved


@cleanup_group.command("categories")
def cleanup_categories():
    """List every cleanup category and its purpose."""
    from .cleanup import scan
    reports = scan(Config())    # with no folders set, so the cabinet isn't searched
    tbl = Table(title="Cleanup categories", box=box.ROUNDED)
    tbl.add_column("Key", style="cyan")
    tbl.add_column("Label")
    tbl.add_column("Safe", justify="center")
    tbl.add_column("Description")
    for r in reports.values():
        tbl.add_row(
            r.key,
            r.label,
            "[green]yes[/green]" if r.safe else "[yellow]no[/yellow]",
            r.description,
        )
    console.print(tbl)
    console.print(
        "\n[dim]Use [cyan]spindoctor cleanup audit[/cyan] to see how much disk each one uses, "
        "or [cyan]spindoctor cleanup run --include <key>[/cyan] to remove.[/dim]"
    )


@cleanup_group.command("audit")
@click.option("--detail", is_flag=True, help="List every individual file under each category.")
@click.option("--category", "-c", "categories", multiple=True,
              help="Limit audit to one or more category keys (repeatable, comma-separated).")
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write a CSV summary to this path.")
@click.option("--older-than", type=int, default=None, metavar="DAYS",
              help="Only count files older than DAYS, as `cleanup run --older-than` removes them.")
@click.option("--keep-recent", type=int, default=None, metavar="N",
              help="Leave out what `cleanup run --keep-recent N` would keep.")
@click.option("--json", "as_json", is_flag=True, help="Print the categories as JSON, with sizes in bytes.")
def cleanup_audit(detail: bool, categories: tuple[str, ...], report_csv: Optional[str],
                  older_than: Optional[int], keep_recent: Optional[int], as_json: bool):
    """Show disk usage for each SpinDoctor cache and manifest category.

    \b
    Examples:
      spindoctor cleanup audit
      spindoctor cleanup audit --detail
      spindoctor cleanup audit -c metadata-cache -c db-backups
      spindoctor cleanup audit --older-than 30 --keep-recent 3
      spindoctor cleanup audit --report D:\\cleanup.csv
    """
    from .cleanup import CATEGORY_KEYS, filter_files, format_size, scan

    keys: Optional[list[str]] = None
    if categories:
        keys = []
        for token in categories:
            for raw in token.split(","):
                t = raw.strip().lower()
                if not t:
                    continue
                if t not in CATEGORY_KEYS:
                    err_console.print(f"[red]Unknown category:[/red] {t}")
                    sys.exit(2)
                keys.append(t)

    config = _cfg()
    reports = scan(config, keys=keys)
    for r in reports.values():
        r.files = filter_files(r.files, older_than_days=older_than, keep_recent=keep_recent)

    if as_json:
        if report_csv:
            _write_cleanup_audit_csv(reports, Path(report_csv))
        click.echo(json.dumps([{
            "key": r.key, "label": r.label, "description": r.description, "note": r.note,
            "location": r.location, "safe": r.safe, "files": r.count, "bytes": r.total_bytes,
        } for r in reports.values()]))
        return

    summary = Table(title="SpinDoctor cleanup audit", box=box.ROUNDED)
    summary.add_column("Category", style="cyan")
    summary.add_column("Safe", justify="center")
    summary.add_column("Files", justify="right")
    summary.add_column("Size", justify="right")
    summary.add_column("Oldest")
    summary.add_column("Newest")
    summary.add_column("Location", style="dim")

    grand_bytes = 0
    grand_files = 0
    for r in reports.values():
        grand_bytes += r.total_bytes
        grand_files += r.count
        summary.add_row(
            r.key,
            "[green]✓[/green]" if r.safe else "[yellow]![/yellow]",
            str(r.count) if r.count else "[dim]0[/dim]",
            format_size(r.total_bytes) if r.count else "[dim]—[/dim]",
            _cleanup_format_mtime(r.oldest_mtime),
            _cleanup_format_mtime(r.newest_mtime),
            r.location,
        )

    console.print(summary)
    console.print(
        f"\n[bold]Total:[/bold] {grand_files} file(s), "
        f"[bold]{format_size(grand_bytes)}[/bold] across {len(reports)} categor"
        f"{'y' if len(reports) == 1 else 'ies'}."
    )

    notes = [(r.label, r.note) for r in reports.values() if r.note and r.count]
    if notes:
        console.print("\n[dim]Notes:[/dim]")
        for label, note in notes:
            console.print(f"  [yellow]•[/yellow] [bold]{escape(label)}[/bold]: {note}")

    if detail:
        for r in reports.values():
            if not r.count:
                continue
            console.print(f"\n[bold]{escape(r.label)}[/bold]  [dim]({r.key})[/dim]")
            tbl = Table(box=box.SIMPLE)
            tbl.add_column("Modified", style="dim")
            tbl.add_column("Size", justify="right")
            tbl.add_column("Path")
            for f in sorted(r.files, key=lambda x: x.mtime, reverse=True):
                tbl.add_row(
                    _cleanup_format_mtime(f.mtime),
                    format_size(f.size),
                    str(f.path),
                )
            console.print(tbl)

    if report_csv:
        _write_cleanup_audit_csv(reports, Path(report_csv))
        console.print(f"\n[dim]Report saved:[/dim] {report_csv}")


@cleanup_group.command("run")
@click.option("--include", "-i", multiple=True,
              help="Categories to clean. Use 'all', 'safe', or a key (repeatable, comma-separated).")
@click.option("--exclude", "-x", multiple=True,
              help="Categories to skip (repeatable, comma-separated).")
@click.option("--include-unsafe", is_flag=True,
              help="With --include all/safe, also include unsafe categories (backups, manifests, "
                   "and match, media and title choices).")
@click.option("--older-than", type=int, default=None, metavar="DAYS",
              help="Only remove files older than DAYS (by mtime).")
@click.option("--keep-recent", type=int, default=None, metavar="N",
              help="Keep the N newest backups of each file (per folder for undo manifests), remove the rest. "
                   "Cache files count together, per category.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually delete. Without this flag the command runs as a dry-run.")
@click.option("--prune-empty-dirs", is_flag=True,
              help="After deleting files, remove SpinDoctor's own cache folders that are now empty. "
                   "Folders in HyperSpin, LEDBlinky or the ROMs are left alone.")
@click.option("--yes", "-y", "skip_confirm", is_flag=True,
              help="Skip the interactive confirmation prompt.")
@click.option("--verbose", is_flag=True,
              help="Print the full path of each file as it is removed.")
def cleanup_run(
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    include_unsafe: bool,
    older_than: Optional[int],
    keep_recent: Optional[int],
    apply_changes: bool,
    prune_empty_dirs: bool,
    skip_confirm: bool,
    verbose: bool,
):
    """Remove cached files. Defaults to dry-run; pass --apply to actually delete.

    \b
    Examples:
      # Preview what 'all safe caches' would remove
      spindoctor cleanup run --include safe
      \b
      # Actually clear API + match caches
      spindoctor cleanup run --include metadata-cache,match-cache --apply
      \b
      # Trim DB backups to the 5 most recent of each database
      spindoctor cleanup run --include db-backups --keep-recent 5 --apply
      \b
      # Drop scraper cache files older than 90 days
      spindoctor cleanup run --include metadata-cache --older-than 90 --apply
      \b
      # Wipe everything (caution: includes backups and undo manifests)
      spindoctor cleanup run --include all --include-unsafe --apply

    Categories: see [cyan]spindoctor cleanup categories[/cyan].
    """
    from .cleanup import filter_files, format_size, prune_empty_dirs as _prune
    from .cleanup import remove as _remove
    from .cleanup import scan

    if not include:
        err_console.print(
            "[red]No --include specified.[/red] "
            "Try [cyan]--include safe[/cyan] for caches, or "
            "[cyan]spindoctor cleanup categories[/cyan] for the full list."
        )
        sys.exit(2)

    keys = _cleanup_resolve_keys(include, exclude, include_unsafe)
    if not keys:
        err_console.print("[yellow]No categories selected after applying filters.[/yellow]")
        sys.exit(2)

    config = _cfg()
    reports = scan(config, keys=keys)

    pending: list[tuple[str, list]] = []
    total_files = 0
    total_bytes = 0
    for key in keys:
        report = reports[key]
        targets = filter_files(
            report.files,
            older_than_days=older_than,
            keep_recent=keep_recent,
        )
        if targets:
            pending.append((key, targets))
            total_files += len(targets)
            total_bytes += sum(f.size for f in targets)

    mode = "[bold red]APPLY[/bold red]" if apply_changes else "[bold yellow]DRY-RUN[/bold yellow]"
    console.print(f"\n{mode} — {total_files} file(s), {format_size(total_bytes)} selected.\n")

    if not pending:
        console.print("[dim]Nothing to remove.[/dim]")
        return

    plan_tbl = Table(box=box.ROUNDED)
    plan_tbl.add_column("Category", style="cyan")
    plan_tbl.add_column("Files", justify="right")
    plan_tbl.add_column("Size", justify="right")
    plan_tbl.add_column("Notes", style="dim")
    for key, targets in pending:
        report = reports[key]
        notes = []
        if not report.safe:
            notes.append("[yellow]unsafe[/yellow]")
        if report.note:
            notes.append(report.note)
        plan_tbl.add_row(
            key,
            str(len(targets)),
            format_size(sum(f.size for f in targets)),
            " · ".join(notes) if notes else "",
        )
    console.print(plan_tbl)

    if not apply_changes:
        console.print(
            "\n[dim]Dry-run only. Re-run with [cyan]--apply[/cyan] to delete.[/dim]"
        )
        if total_files:
            console.print(
                "[dim]Tip: add [cyan]--include[/cyan] '<category>' or [cyan]"
                "--keep-recent N[/cyan] to narrow the selection.[/dim]"
            )
        return

    if not skip_confirm:
        unsafe_in_plan = [k for k, _ in pending if not reports[k].safe]
        prompt = f"Permanently delete {total_files} file(s) ({format_size(total_bytes)})?"
        if unsafe_in_plan:
            prompt = (
                f"[!] Plan includes unsafe categories: {', '.join(unsafe_in_plan)}.\n"
                + prompt
            )
        if not click.confirm(prompt, default=False):
            console.print("[yellow]Canceled — nothing was deleted.[/yellow]")
            return

    grand_removed = 0
    grand_bytes = 0
    grand_failed: list[tuple] = []
    pruned_roots: list[Path] = []
    for key, targets in pending:
        result = _remove(targets, dry_run=False)
        grand_removed += result.count_removed
        grand_bytes += result.bytes_freed
        grand_failed.extend(result.failed)
        if reports[key].own_folder:
            pruned_roots.append(Path(reports[key].location))
        if verbose:
            for p in result.removed:
                console.print(f"  [red]-[/red] {p}")
        console.print(
            f"  [green]✓[/green] {key}: removed {result.count_removed} "
            f"({format_size(result.bytes_freed)})"
            + (f" — [red]{len(result.failed)} failed[/red]" if result.failed else "")
        )

    if prune_empty_dirs:
        n = _prune(pruned_roots)
        if n:
            console.print(f"  [green]✓[/green] Pruned {n} empty director{'y' if n == 1 else 'ies'}.")

    console.print(
        f"\n[green]✓ Cleanup complete.[/green] Removed {grand_removed} file(s), "
        f"freed [bold]{format_size(grand_bytes)}[/bold]."
    )
    if grand_failed:
        console.print(f"[red]{len(grand_failed)} file(s) could not be removed:[/red]")
        for path, err in grand_failed[:10]:
            console.print(f"  [red]·[/red] {path}: {err}")
        _mark_failed()


class _SourceParam(click.ParamType):
    """``--source``: one source, or a comma list asked in that order."""

    name = "source"

    def get_metavar(self, param, ctx=None):  # click < 8.2 passes no ctx
        return "[screenscraper|thegamesdb|launchbox|libretro|arcadedb|both|A,B,...]"

    def convert(self, value, param, ctx):
        from .scraper import SINGLE_SOURCES, SOURCE_ALIASES, parse_source_list
        if value is None or value == "":
            return None
        try:
            parts = parse_source_list(str(value))
        except ValueError as e:
            self.fail(str(e), param, ctx)
        if len(parts) == 1 and parts[0] not in SOURCE_ALIASES + SINGLE_SOURCES:
            self.fail(
                f"{value!r} is not a source (use {', '.join(SINGLE_SOURCES + ('both',))}, "
                f"or a comma list such as launchbox,thegamesdb)", param, ctx,
            )
        return ",".join(parts) or None


_SOURCE_HELP = ("Scraper to use, or a comma list asked in that order, each "
                "filling what the ones before it lack (e.g. launchbox,thegamesdb). "
                "Default: both when credentials exist, else whichever is configured.")


# ─── match ────────────────────────────────────────────────────────────────────

@cli.group("match")
def match_group():
    """Manage cached metadata match decisions."""


@match_group.command("list")
@_single_system_option("--system", "-s", default=None)
@click.option("--json", "as_json", is_flag=True, help="Print them as JSON: system, then game, then the choice.")
def match_list(system: Optional[str], as_json: bool):
    """Show cached match selections."""
    from .matcher import list_cache, SKIP_SENTINEL
    cached = list_cache(system)
    if as_json:
        click.echo(json.dumps({name: {rom: "skip" if chosen == SKIP_SENTINEL else chosen
                                      for rom, chosen in games.items()} for name, games in cached.items()}))
        return
    if not cached:
        console.print("[dim]No cached match decisions.[/dim]")
        return
    tbl = Table(title="Cached Match Decisions", box=box.ROUNDED)
    tbl.add_column("System")
    tbl.add_column("ROM name", style="yellow")
    tbl.add_column("Chosen ID / Action", style="cyan")
    for sys_name, entries in sorted(cached.items()):
        for rom_name, chosen in sorted(entries.items()):
            action = "[dim]skip[/dim]" if chosen == SKIP_SENTINEL else chosen
            tbl.add_row(sys_name, rom_name, action)
    console.print(tbl)


@match_group.command("candidates")
@_single_system_option("--system", "-s", required=True)
@click.option("--game", "-g", required=True, help="The game's name in the wheel.")
@click.option("--source", default=None, type=_SourceParam(), help=_SOURCE_HELP)
@click.option("--json", "as_json", is_flag=True, help="Print them as JSON.")
def match_candidates(system: str, game: str, source: Optional[str], as_json: bool):
    """List the online games that one of yours could be, the most alike first.

    Changes nothing. Save the right one with `match set`.
    """
    from .scraper import MetadataError, build_client

    config = _checked_cfg()
    system = _resolve_systems(config, system, False)[0]
    try:
        client = build_client(config, source)
        found = client.fetch_with_search(game, system, threshold=config.match_threshold)
        errors = list(getattr(client, "source_errors", ()))
        if found and found[0].match_score >= config.match_threshold:
            # A sure match is the only one a run gets; here the others count too.
            try:
                found = found + client.search(game, system)
            except MetadataError as e:
                errors.append(str(e))
    except MetadataError as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)
    games = {(c.source, c.source_id): c for c in reversed(found) if c.source_id}
    ranked = sorted(reversed(list(games.values())), key=lambda c: c.match_score, reverse=True)
    if as_json:
        click.echo(json.dumps({"errors": errors, "games": [{
            "choice": f"{c.source}:{c.source_id}", "name": c.name, "year": c.year, "maker": c.manufacturer,
            "alike": round(c.match_score, 3), "source": _source_id_text(c), "link": c.source_url,
        } for c in ranked]}))
        return
    for error in errors:
        err_console.print(f"[yellow]{escape(error)}[/yellow]")
    if not ranked:
        console.print(f"[yellow]No online game looks like {escape(game)}.[/yellow]")
        return
    tbl = Table(title=f"What {escape(game)} could be", box=box.ROUNDED)
    for heading in ("Choice", "Title", "Year", "Made by", "Alike"):
        tbl.add_column(heading)
    for c in ranked:
        tbl.add_row(*map(escape, (f"{c.source}:{c.source_id}", c.name, c.year, c.manufacturer, f"{c.match_score:.0%}")))
    console.print(tbl)
    console.print("To save one: [cyan]spindoctor match set --system NAME --game NAME CHOICE[/cyan]")


@match_group.command("set")
@_single_system_option("--system", "-s", required=True)
@click.option("--game", "-g", required=True, help="The game's name in the wheel.")
@click.argument("choice")
def match_set(system: str, game: str, choice: str):
    """Save which online game one of yours is, or that it has none.

    CHOICE is one from `match candidates`, such as screenscraper:5775, or
    "skip" to leave the game out of fetch-meta and fetch-media.

    \b
    A ScreenScraper or TheGamesDB game is saved as the game's ID
    (config game-override), which every run uses. Another source's game is
    used by the runs that ask that source.

    \b
    Examples:
      spindoctor match candidates --system NES --game "Pixel Rally"
      spindoctor match set --system NES --game "Pixel Rally" screenscraper:5775
      spindoctor match set --system NES --game "Pixel Rally" skip
      spindoctor match clear --system NES --game "Pixel Rally" --yes
    """
    from .matcher import SKIP_SENTINEL, load_cache, save_cache
    from .scraper import SINGLE_SOURCES

    config = _checked_cfg()
    system = _resolve_systems(config, system, False)[0]
    source, _, source_id = choice.partition(":")
    source, skip = source.strip().lower(), choice.strip().lower() == "skip"
    own_id = source in ("screenscraper", "thegamesdb")
    if not skip and (source not in SINGLE_SOURCES or not source_id.strip()
                     or (own_id and not source_id.strip().isdigit())):
        raise click.BadParameter(
            f"{choice!r} is not a choice. Use one from `match candidates`, such as screenscraper:5775, or skip.",
            param_hint="CHOICE")
    if game not in load_database(system, config.databases_dir).games():
        raise click.ClickException(f"{system}'s database has no game named {game}.")

    choices = load_cache(system)
    ids = dict(config.game_overrides.get(system, {}).get(game, {}))
    if own_id:
        choices.pop(game, None)
        ids[f"{source}_id"] = int(source_id)
    else:
        choices[game] = SKIP_SENTINEL if skip else f"{source}:{source_id.strip()}"
        # A saved ID comes before a choice, so it would undo this one.
        for name in ("screenscraper", "thegamesdb"):
            old = ids.pop(f"{name}_id", None)
            if old:
                console.print(f"  This replaces the saved {name} ID {old}.")
    if ids != config.game_overrides.get(system, {}).get(game, {}):
        _save_game_ids(config, system, game, ids)
    save_cache(system, choices)
    console.print(f"[green]✓[/green] {escape(game)} on {escape(system)} "
                  + ("is left out of downloads." if skip else f"is {escape(source)}:{escape(source_id.strip())}."))


@match_group.command("clear")
@_single_system_option("--system", "-s", default=None, help="Clear only this system.")
@click.option("--game", "-g", default=None, help="Clear only this game's choice. Requires --system.")
@click.confirmation_option(prompt="Clear cached match decisions?")
def match_clear(system: Optional[str], game: Optional[str]):
    """Delete cached match selections so games are re-evaluated."""
    from .matcher import clear_cache, load_cache, save_cache
    if game:
        if not system:
            raise click.UsageError("--game requires --system NAME.")
        choices = load_cache(system)
        if choices.pop(game, None) is None:
            console.print(f"[yellow]{escape(game)} has no saved choice on {escape(system)}.[/yellow]")
            return
        save_cache(system, choices)
        console.print(f"[green]✓[/green] Cleared the saved choice of {escape(game)} on {escape(system)}.")
        return
    n = clear_cache(system)
    console.print(f"[green]✓[/green] Cleared {n} cache file(s).")


# ─── metadata sources ─────────────────────────────────────────────────────────

def _note_source_errors(client, game_name: str, failed: dict, out) -> None:
    """Say when a source failed for a game that another source answered.

    *failed* collects source → games. A source that is down fails for every
    game, so only its first failure is shown in full; the rest are counted by
    :func:`_print_source_errors`.
    """
    for error in getattr(client, "source_errors", ()):
        label = error.partition(":")[0]
        games = failed.setdefault(label, [])
        games.append(game_name)
        if len(games) == 1:
            out.print(f"  [yellow]{label} failed for {escape(game_name)}, so only what other "
                      f"sources have was used:[/yellow] {escape(error)}")


class _Lookups:
    """The lookups of one run: how many failed, and when to stop asking.

    A source that refuses the login, or can't be reached, does the same for
    every other game, and each try takes time or counts against the allowance.
    """

    _MOST_UNREACHABLE = 3       # games in a row

    def __init__(self) -> None:
        self.asked = self.went_wrong = self._unreachable = 0
        self.stopped = False
        self.not_started: dict[str, int] = {}   # system → games it has to look up

    def answered(self) -> None:
        self._unreachable = 0

    def failed(self, error, out) -> None:
        """Count *error* (a MetadataError), and stop the run when the next game would end the same."""
        self.went_wrong += 1
        causes = getattr(error, "source_errors", ()) or (str(error),)
        if error.answered:
            self._unreachable = 0       # another source works
        elif all(_is_fatal_scraper_error(cause) for cause in causes):
            self._stop(out, "The source would answer the same for every other game. Check its login in Setup, "
                            "or wait if the message says that the lookups are used up.")
        elif all(_is_fatal_scraper_error(cause) or _is_network_error(cause) for cause in causes):
            self._unreachable += 1
            if self._unreachable >= self._MOST_UNREACHABLE:
                self._stop(out, f"No connection for {self._unreachable} games in a row. Check the internet connection.")
        else:
            self._unreachable = 0

    def _stop(self, out, why: str) -> None:
        self.stopped = True
        out.print(f"  [red bold]Stopped looking up games.[/red bold] {why}")
        _mark_failed()

    def skip_system(self, sys_name: str, games: int) -> None:
        self.not_started[sys_name] = games
        console.print(f"  [yellow]{games} game(s) not looked up, as the run stopped.[/yellow]")

    def finish(self) -> None:
        if self.not_started:
            console.print(f"\n  [yellow bold]Systems not looked up ({len(self.not_started)}):[/yellow bold]")
            for sys_name, games in self.not_started.items():
                console.print(f"    {escape(sys_name)}: [yellow]{games} game(s)[/yellow]")
        if self.went_wrong and self.went_wrong == self.asked:
            _mark_failed()


def _has_games_to_look_up(config: Config, db, sys_name: str) -> bool:
    """Say so when a system has no games in its database: that isn't complete."""
    if db.games():
        return True
    known = {name.casefold(): name for name in get_systems(config)}
    if sys_name.casefold() in known:
        console.print(
            "  [yellow]No games in its database yet, so there is nothing to look up.[/yellow] "
            f"Add them first: [cyan]update-db --system \"{escape(sys_name)}\" --apply[/cyan] "
            "(in the app: New ROMs on Metadata & Media)."
        )
    else:
        from difflib import get_close_matches

        near = get_close_matches(sys_name.casefold(), list(known), n=1)
        hint = f" Did you mean {escape(known[near[0]])}?" if near else ""
        err_console.print(f"  [red]There is no system named {escape(sys_name)}.[/red]{hint}")
        _mark_failed()
    return False


def _print_source(client) -> None:
    """Say which source(s) a run asks: the default depends on which logins exist."""
    from .scraper import sources_used

    names = sources_used(client)
    if names:
        console.print(f"[dim]{'Sources' if len(names) > 1 else 'Source'}: {', then '.join(names)}[/dim]")


def _saved_ids(client, sys_name: str, game_name: str) -> "tuple[list[str], list[str]]":
    """The source IDs set for a game (``config game-override``), as text: those
    of a source this run asks, and the others."""
    from .scraper import sources_used

    asked, saved = sources_used(client), get_game_override(sys_name, game_name)
    used, unused = [], []
    for key, label in (("screenscraper_id", "ScreenScraper"), ("thegamesdb_id", "TheGamesDB")):
        if saved.get(key) and asked:
            (used if label in asked else unused).append(f"{label} ID {saved[key]}")
    return used, unused


def _note_unused_ids(client, sys_name: str, game_name: str, out) -> None:
    used, unused = _saved_ids(client, sys_name, game_name)
    if unused and not used:
        out.print(f"  [yellow]{escape(game_name)} is looked up by its name:[/yellow] its {' and '.join(unused)} "
                  "needs that source.")


def _nothing_found(client, sys_name: str, game_name: str) -> str:
    """Why a game without a candidate has none."""
    used, _unused = _saved_ids(client, sys_name, game_name)
    return f"nothing found for its {' and '.join(used)}" if used else "no match found"


def _print_source_errors(failed: dict) -> None:
    for label, games in failed.items():
        console.print(f"  [yellow]{label} failed for {len(games)} game(s).[/yellow] What it has for "
                      "them is missing here. Run again when it works to fill that in.")


def _source_id_text(candidate) -> str:
    """Where a candidate is from, with its ID if ``config game-override`` takes it."""
    from .scraper import _SOURCE_LABELS

    label = _SOURCE_LABELS.get(candidate.source, candidate.source)
    if candidate.source in ("screenscraper", "thegamesdb") and candidate.source_id:
        return f"{label} ID {candidate.source_id}"
    return label


def _settle_matches(candidates_map: dict, sys_name: str, threshold: float,
                    interactive: bool, skip_ambiguous: bool, titles: dict) -> tuple[dict, dict]:
    """Which game each name in *candidates_map* (name → candidates) is.

    The rules of both ``fetch-meta`` and ``fetch-media``: an ID set for the
    game comes first, then a saved choice or skip, then a best match of at
    least *threshold*. The rest are
    ambiguous: left out, asked about, or settled for the one the source has
    under the ROM's file name, else for the best match when it looks like the
    game at all. A set name such as ``sf2`` looks like no title, so the game's
    own title in *titles* (name → description) counts too. Returns the settled
    games, and the ambiguous ones with their candidates.
    """
    from .matcher import (
        AUTO_BEST_MIN_SCORE, cached_match, choose_match, load_cache, partition_by_confidence,
    )
    from .romutils import similarity

    # Load once per system, not once for every auto-match.
    decisions = load_cache(sys_name)
    settled, undecided = {}, {}
    for name, cands in candidates_map.items():
        saved_ids = get_game_override(sys_name, name)
        forced = next((c for c in cands if c.source_id
                       and str(c.source_id) == str(saved_ids.get(f"{c.source}_id"))), None)
        resolved, chosen = (True, forced) if forced else cached_match(name, cands, decisions)
        if not resolved:
            undecided[name] = cands
        elif chosen is not None:
            settled[name] = chosen
    sure, ambiguous = partition_by_confidence(undecided, auto_threshold=threshold)
    settled.update(sure)

    if ambiguous and skip_ambiguous:
        # Used by the GUI, so the subprocess never blocks on stdin.
        console.print(f"\n[yellow]{len(ambiguous)}[/yellow] game(s) without a sure match "
                      f"(confidence < {threshold:.0%}) are left out. The closest ones are:")
        for name, cands in ambiguous.items():
            console.print(f"  {escape(name)}")
            for cand in cands[:3]:
                year = f" ({cand.year})" if cand.year else ""
                console.print(f"    {escape(cand.name)}{escape(year)}, {cand.match_score:.0%}, "
                              f"{escape(_source_id_text(cand))}")
        console.print("To pick one, use [cyan]match candidates[/cyan] and [cyan]match set[/cyan] (in the app: "
                      "Fix one game on Metadata & Media), then run this again.")
    elif ambiguous and interactive:
        console.print(
            f"\n[yellow]{len(ambiguous)}[/yellow] game(s) need manual selection "
            f"(confidence < {threshold:.0%}):"
        )
        for name, cands in ambiguous.items():
            chosen = choose_match(name, cands, sys_name, auto_best=False, interactive=True)
            if chosen:
                settled[name] = chosen
    elif ambiguous:
        # Non-interactive: auto-pick best candidate
        close, far = {}, {}
        for name, cands in ambiguous.items():
            best = next((c for c in cands if c.by_file_name), cands[0])
            score = max(best.match_score, similarity(titles.get(name) or name, best.name))
            (close if best.by_file_name or score >= AUTO_BEST_MIN_SCORE else far)[name] = best
        settled.update(close)
        for games, what in (
            (close, f"without a sure match (confidence < {threshold:.0%}) get the best one:"),
            (far, f"are left out, as their best match looks too different (less than {AUTO_BEST_MIN_SCORE:.0%} "
                  "alike). To take one of these, correct the game's name or description, or set its ID:"),
        ):
            if games:
                console.print(f"\n[yellow]{len(games)}[/yellow] game(s) {what}")
            for name, best in games.items():
                how = ", found by its file name" if best.by_file_name else ""
                which = f", {escape(_source_id_text(best))}" if games is far else ""
                console.print(f"  {escape(name)} → {escape(best.name)} ({best.match_score:.0%}{how}){which}")
    return settled, ambiguous


# ─── fetch-meta ───────────────────────────────────────────────────────────────

# What fetch-meta fills in, and with --all-games replaces.
_FETCHED_FIELDS = ("manufacturer", "year", "genre", "rating", "players")


@cli.command("fetch-meta")
@_system_options
@click.option("--game", "-g", default=None,
              help="Limit to a single game name (exact match, no extension). Requires --system.")
@click.option("--source", default=None, type=_SourceParam(), help=_SOURCE_HELP)
@click.option("--all-games", "fetch_all", is_flag=True,
              help="Refresh metadata for every game, even complete ones: what the source "
                   "has replaces what is filled in.")
@click.option("--interactive/--auto-best", "interactive", default=None,
              help="Prompt when no match is sure enough, or take the best one if it is "
                   "at least 60% alike, or found by its file name (default: from config).")
@click.option("--skip-ambiguous", is_flag=True,
              help=("Skip ambiguous matches instead of prompting or auto-"
                    "picking. Useful from non-TTY contexts (the GUI uses "
                    "this to avoid stdin hangs)."))
@click.option("--threshold", default=None, type=float,
              help="Fuzzy confidence (0 to 1) at which a match is sure and taken unasked "
                   "(default: from config).")
@click.option("--no-cache", is_flag=True,
              help="Force-refresh: ignore the disk-cached API responses.")
@click.option("--clear-cache", is_flag=True,
              help="Delete cached API responses (for the targeted system or all) and exit.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit metadata writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None)
def fetch_meta(system, all_systems, game, source, fetch_all,
               interactive, skip_ambiguous, threshold, no_cache, clear_cache,
               apply_changes, output_dir):
    """Fetch and update game metadata in the Hyperspin XML databases.

    For each game with missing fields, SpinDoctor queries the metadata source.
    When a ROM name contains variant tags (region, version, revision) those are
    normalized before searching so each ROM variant is looked up individually.
    If multiple candidates are found you can select the correct one interactively;
    your choice is saved to ~/.spindoctor/match_cache/ and reused on future runs.

    Only empty fields are filled in. With --all-games, manufacturer, year,
    genre, rating and players are set to what the source has, also where the
    game already had a value; each replaced value is listed with its new one,
    in the preview too. A description is never replaced.
    """
    config = _checked_cfg()

    # `game` (the --game filter) gets shadowed below by per-system `for
    # game in targets:` loops — capture the original value now so the next
    # system and the audit-export scoping at the end still see it.
    game_filter = game

    from .scraper import MetadataError, build_client, build_metadata_cache

    if clear_cache:
        cache = build_metadata_cache(config)
        src = source or None
        sys_name = system if system else None
        # A list clears each of its sources' caches.
        n = sum(cache.clear(source=s, system=sys_name)
                for s in (src.split(",") if src else [None]))
        scope = (
            f"all systems for {src}" if src and not sys_name else
            f"{sys_name} ({src or 'all sources'})" if sys_name else
            "all sources"
        )
        console.print(f"[green]✓[/green] Cleared {n} cache file(s) for {scope}.")
        return

    systems = _resolve_systems(config, system, all_systems, own_games=True)

    do_interactive = config.interactive_matching if interactive is None else interactive
    match_thresh = threshold if threshold is not None else config.match_threshold

    try:
        client = build_client(config, source, use_cache=not no_cache)
    except MetadataError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    out_base = Path(output_dir) if output_dir else None
    _print_dry_run(apply_changes)
    _print_source(client)

    if game and not system:
        err_console.print("[red]--game requires --system NAME (one system at a time).[/red]")
        sys.exit(1)

    # Consolidated cross-system summary, printed after the loop below —
    # (system_name, game_name, reason).
    all_unresolved: list[tuple[str, str, str]] = []
    lookups = _Lookups()

    for sys_name in systems:
        console.print(f"\n[blue bold]{sys_name}[/blue bold]")
        db = load_database(sys_name, config.databases_dir)
        if not _has_games_to_look_up(config, db, sys_name):
            continue

        if fetch_all:
            targets = [g for g in db.games().values()
                       if not config.is_ignored(g.name, sys_name)]
        else:
            targets = [g for g in db.iter_incomplete()
                       if not config.is_ignored(g.name, sys_name)]

        if game_filter:
            game_targets = [g for g in targets if g.name == game_filter]
            if not game_targets:
                # Game may be complete — check full game list and proceed anyway.
                all_game_objs = [g for g in db.games().values()
                                 if not config.is_ignored(g.name, sys_name)]
                found = next((g for g in all_game_objs if g.name == game_filter), None)
                if found:
                    console.print(
                        f"  {escape(game_filter)}: metadata already complete, so its values stay. "
                        "To replace them, add [cyan]--all-games[/cyan] "
                        "(in the app: Replace info that is filled in)."
                    )
                    targets = [found]
                else:
                    err_console.print(
                        f"[red]Game '{game_filter}' not found in {sys_name} database.[/red]"
                    )
                    _mark_failed()
                    continue
            else:
                targets = game_targets

        if not targets:
            console.print("  [green]All metadata complete (or all ignored).[/green]")
            continue

        if lookups.stopped:
            lookups.skip_system(sys_name, len(targets))
            continue

        console.print(f"  Looking up metadata for [cyan]{len(targets)}[/cyan] games…")

        # ── Phase 1: collect all candidates ──────────────────────────────────
        candidates_map: dict[str, list] = {}
        not_found: dict[str, str] = {}      # game name → why it has no candidates
        not_tried = 0                       # of these, the ones the run stopped before
        failed_sources: dict[str, list[str]] = {}

        with _make_progress(count=True) as prog:
            task = prog.add_task("Searching…", total=len(targets))
            for game in targets:
                if lookups.stopped:
                    not_found[game.name] = "not looked up, as the run stopped"
                    not_tried += 1
                    prog.advance(task)
                    continue
                prog.update(task, description=f"[dim]{escape(game.name[:40])}[/dim]")
                _note_unused_ids(client, sys_name, game.name, prog.console)
                lookups.asked += 1
                try:
                    cands = client.fetch_with_search(game.name, sys_name,
                                                     threshold=match_thresh)
                    _note_source_errors(client, game.name, failed_sources, prog.console)
                    lookups.answered()
                    if cands:
                        candidates_map[game.name] = cands
                    else:
                        not_found[game.name] = _nothing_found(client, sys_name, game.name)
                except MetadataError as e:
                    if e.answered:
                        _note_source_errors(e, game.name, failed_sources, prog.console)
                        not_found[game.name] = "no match found, and a source failed"
                    else:
                        not_found[game.name] = "the lookup failed"
                        prog.console.print(f"  [red]Error for {escape(game.name)}:[/red] {escape(str(e))}")
                    lookups.failed(e, prog.console)
                prog.advance(task)

        # ── Phase 2: resolve ambiguous matches ────────────────────────────────
        auto_resolved, ambiguous = _settle_matches(
            candidates_map, sys_name, match_thresh, do_interactive, skip_ambiguous,
            {g.name: g.description for g in targets},
        )

        # ── Phase 3: apply updates ────────────────────────────────────────────
        updated = replaced_count = 0
        for game in targets:
            meta = auto_resolved.get(game.name)
            if not meta:
                continue
            found = {f: getattr(meta, f) for f in _FETCHED_FIELDS
                     if getattr(meta, f) and (fetch_all or not getattr(game, f))}
            if not found and game.description:
                console.print(f"  [dim]·[/dim] {escape(game.name)}: nothing to fill in")
                continue
            replaced = [(f, getattr(game, f), new) for f, new in found.items()
                        if getattr(game, f) and str(getattr(game, f)) != str(new)]
            if not apply_changes:
                fills = [f"{f} {new}" for f, new in found.items() if not getattr(game, f)]
                if not game.description:
                    fills.insert(0, f"description {meta.name or game.name}")
                console.print(f"  [dim]+[/dim] {escape(game.name)} → {escape(repr(meta.name))}"
                              + (f" ({escape(', '.join(fills))})" if fills else ""))
            elif replaced:
                console.print(f"  [dim]+[/dim] {escape(game.name)} → {escape(repr(meta.name))}")
            for field, before, after in replaced:
                console.print(f"      {'replaced' if apply_changes else 'would replace'} {field}: "
                              f"{escape(str(before))} → [yellow]{escape(str(after))}[/yellow]")
            replaced_count += len(replaced)
            if apply_changes:
                if not game.description:
                    game.description = meta.name or game.name
                for field, value in found.items():
                    setattr(game, field, value)
                db.update_game(game)
            updated += 1

        for target in targets:
            if not auto_resolved.get(target.name):
                reason = not_found.get(target.name, "ambiguous — skipped")
                all_unresolved.append((sys_name, target.name, reason))

        console.print(
            f"  Updated: [green]{updated}[/green]  "
            f"Ambiguous: [yellow]{len(ambiguous)}[/yellow]  "
            f"Not found: [red]{len(not_found) - not_tried}[/red]"
            + (f"  Not looked up: [red]{not_tried}[/red]" if not_tried else "")
        )
        if replaced_count:
            console.print(f"  {'Replaced' if apply_changes else 'Would replace'} "
                          f"[yellow]{replaced_count}[/yellow] value(s) that were already filled in.")
        _print_source_errors(failed_sources)

        if apply_changes and updated > 0:
            saved = _save_system_db(db, config, sys_name, out_base)
            console.print(f"  [green]Saved:[/green] {saved}")

    # Consolidated cross-system summary, mirroring fetch-media's — read
    # just the last few lines of a long `--all` run instead of scrolling
    # back through every system's per-game output.
    if all_unresolved:
        console.print(f"\n  {'─' * 68}")
        console.print(f"  [yellow bold]Games with unresolved metadata ({len(all_unresolved)}):[/yellow bold]")
        for sys_name, gname, reason in all_unresolved:
            console.print(f"    {escape(f'[{sys_name}] {gname}')}: [yellow]{reason}[/yellow]")
    lookups.finish()

    # A dry run writes nothing, the automatic export included.
    _auto_export_audit(config, systems, game_filter=game_filter or None, auto=apply_changes)


# ─── fetch-media ──────────────────────────────────────────────────────────────

_FATAL_SCRAPER_PATTERNS = (
    "500 server error",
    "api error",      # raised by _raise_if_ss_error for any erreur-key response
)

_NETWORK_ERROR_PATTERNS = (
    "max retries exceeded",
    "getaddrinfo",
    "nameresolutionerror",
    "timed out",
    "connection refused",
    "failed to establish a new connection",
    "remotedisconnected",
    "connection reset by peer",
)


def _is_fatal_scraper_error(msg: str) -> bool:
    """Return True when a MetadataError indicates a server/quota problem where
    retrying remaining games would just consume more API quota pointlessly."""
    from .scraper import is_refusal

    lower = msg.lower()
    return is_refusal(msg) or any(p in lower for p in _FATAL_SCRAPER_PATTERNS)


def _is_network_error(msg: str) -> bool:
    """Return True when a MetadataError string indicates a DNS or connection
    failure — i.e. a problem where retrying more games in the same run will
    produce identical failures and burn API quota pointlessly."""
    lower = msg.lower()
    return any(p in lower for p in _NETWORK_ERROR_PATTERNS)


@cli.command("fetch-media")
@_system_options
@click.option("--game", "-g", default=None,
              help="Limit to a single game name (exact match, no extension). Requires --system.")
@click.option("--types", default=",".join(MEDIA_TYPES),
              help=f"Comma-separated types. Options: {', '.join(MEDIA_TYPES)}")
@click.option("--source", default=None, type=_SourceParam(), help=_SOURCE_HELP)
@click.option("--overwrite", is_flag=True)
@click.option("--pick-media", "pick_media", is_flag=True,
              help="Interactively preview & pick when a media slot has multiple "
                   "candidates (different regions / artwork variants).")
@click.option("--interactive/--auto-best", "interactive", default=None,
              help="Prompt when no match is sure enough, or take the best one if it is "
                   "at least 60% alike, or found by its file name (default: from config), as "
                   "fetch-meta does.")
@click.option("--skip-ambiguous", is_flag=True,
              help=("Skip games without a sure match, and media slots with "
                    "multiple candidates (--pick-media), instead of "
                    "prompting or auto-picking. Useful from "
                    "non-TTY contexts (the GUI, cron, CI)."))
@click.option("--threshold", default=None, type=float,
              help="Fuzzy confidence (0 to 1) at which a match is sure and taken unasked "
                   "(default: from config).")
@click.option("--no-cache", is_flag=True,
              help="Ask the sources again instead of using their saved answers.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit downloads (default: dry-run preview).")
@click.option("--verbose", "-v", is_flag=True,
              help="Print a line per game as metadata is resolved and per slot as "
                   "downloads complete, instead of only the end-of-run summary.")
@click.option("--output-dir", type=click.Path(), default=None)
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write a post-fetch audit CSV to this path (includes before/after "
                   "download results per media slot).")
@click.option("--no-fit", "no_fit", is_flag=True,
              help="Keep downloaded wheel logos at their own size. By default their "
                   "transparent margins are trimmed and they are fitted to the size of "
                   "the wheel's other pictures, which HyperSpin shows as they are.")
def fetch_media(system, all_systems, game, types, source, overwrite, pick_media,
                interactive, skip_ambiguous, threshold, no_cache, apply_changes, verbose,
                output_dir, report_csv, no_fit):
    """Download media assets for games in the database.

    Only downloads media that is missing unless --overwrite is passed.
    Media types: wheel, background, artwork, title, snap, fade, video,
    trailer, sound, theme.

    ``theme``, ``fade`` and ``sound`` are sourced from ScreenScraper only
    (TheGamesDB has no equivalents). Coverage is sparse — for EmuMovies-
    style theme packs, drop the files into a folder and use
    ``spindoctor media-scan SOURCE_DIR --apply`` to bulk-import them.

    Games are matched as in fetch-meta: a match you chose or skipped before
    is used first, and a match below the threshold is asked about, skipped
    (--skip-ambiguous) or taken if it looks enough like the game (--auto-best).
    """
    config = _checked_cfg()
    systems = _resolve_systems(config, system, all_systems, own_games=True)

    # `game` (the --game filter) gets shadowed below by per-system `for
    # game in games:` loops — capture the original value now so the next
    # system and the audit-export scoping at the end still see it.
    game_filter = game

    from .audit import MediaIndex, check_media
    from .media import MediaDownloader
    from .scraper import MetadataError, borrowed_from, build_client

    media_types = [t.strip() for t in types.split(",") if t.strip() in MEDIA_TYPES]
    if not media_types:
        err_console.print(
            f"[red]No valid types. Choose from:[/red] {', '.join(MEDIA_TYPES)}"
        )
        sys.exit(1)

    try:
        client = build_client(config, source, use_cache=not no_cache)
    except MetadataError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    out_path = Path(output_dir) if output_dir else None
    downloader = MediaDownloader(config, output_dir_override=out_path)
    downloader.fit_wheels = not no_fit
    workers = max(1, config.max_concurrent_downloads)
    do_interactive = config.interactive_matching if interactive is None else interactive
    match_thresh = threshold if threshold is not None else config.match_threshold

    _print_dry_run(apply_changes)
    _print_source(client)

    if game and not system:
        err_console.print("[red]--game requires --system NAME (one system at a time).[/red]")
        sys.exit(1)

    # Accumulated across all systems; passed to the audit CSV at the end.
    # Keyed by (system, game_name), as the same ROM name is on many wheels.
    download_log: dict[tuple[str, str], dict[str, str]] = {}
    # Same shape, captured before any downloads run, so the audit CSV can
    # show before/after instead of just the post-run snapshot.
    before_log: dict[tuple[str, str], dict[str, str]] = {}
    # → LaunchBox platform whose version lent the wheel logo.
    borrow_log: dict[tuple[str, str], str] = {}
    lookups = _Lookups()

    for sys_name in systems:
        console.print(f"\n[blue bold]{sys_name}[/blue bold]")
        db = load_database(sys_name, config.databases_dir)
        if not _has_games_to_look_up(config, db, sys_name):
            continue
        games = [
            g for g in db.games().values()
            if not config.is_ignored(g.name, sys_name)
        ]
        if not games:
            console.print("  [yellow]Every game is on the ignore list.[/yellow]")
            continue

        if game_filter:
            games = [g for g in games if g.name == game_filter]
            if not games:
                err_console.print(
                    f"[red]Game '{game_filter}' not found in {sys_name} database.[/red]"
                )
                _mark_failed()
                continue

        def _media_status(base: Path) -> dict:
            index = MediaIndex(sys_name, base) if len(games) > 1 else None
            return {
                g.name: (index.check(g.name) if index is not None
                         else check_media(g.name, sys_name, base)) for g in games
            }

        # What's missing is judged by HyperSpin's own media folders. With
        # --output-dir the downloads go elsewhere, so a file already
        # staged there counts as present too, and re-runs skip it.
        before_status = _media_status(config.media_dir)
        staged_status = _media_status(out_path / "Media") if out_path is not None else {}

        def _needed_types(name: str) -> list[str]:
            if overwrite:
                return list(media_types)
            missing = set(before_status[name].missing())
            if name in staged_status:
                missing &= set(staged_status[name].missing())
            return [mt for mt in media_types if mt in missing]

        # Only games missing one of the requested types are looked up: every
        # lookup costs scraper quota, and most games lack *some* optional
        # type (sound, trailer, fade) they were never asked for.
        needed = {g.name: _needed_types(g.name) for g in games}
        games = [g for g in games if needed[g.name]]
        if not games:
            console.print("  [green]All media present.[/green]")
            continue
        live_paths = MediaDownloader(config) if out_path is not None else downloader

        def _have_path(gname: str, mt: str) -> Path:
            """Where the game's existing *mt* is: staged copy, else the live one."""
            staged = staged_status.get(gname)
            if staged is not None and getattr(staged, mt, False):
                return downloader.media_path(sys_name, gname, mt)
            return live_paths.media_path(sys_name, gname, mt)

        for g in games:
            status = before_status[g.name]
            before_log[(sys_name, g.name)] = {
                mt: str(getattr(status, mt, False)) for mt in media_types
            }

        if lookups.stopped:
            lookups.skip_system(sys_name, len(games))
            download_log.update(((sys_name, g.name), {mt: "aborted" for mt in media_types}) for g in games)
            continue

        console.print(
            f"  Processing [cyan]{len(games)}[/cyan] games · "
            f"types: {', '.join(media_types)} · "
            f"[dim]workers={workers}[/dim]"
        )

        # Per-system download log: game_name → {slot → status_str}
        download_log_sys: dict[str, dict[str, str]] = {}

        # ── Phase 1: gather metadata ────────────────────────────────────────
        candidates_map: dict[str, list] = {}
        failed_sources: dict[str, list[str]] = {}
        meta_errors: dict[str, str] = {}   # game_name → error text
        no_match: list[str] = []           # game_name with no scraper match
        total_fail = 0
        not_tried: set[str] = set()        # the run stopped before these
        with _make_progress(count=True) as prog:
            task = prog.add_task("Resolving metadata…", total=len(games))
            for game in games:
                if lookups.stopped:
                    not_tried.add(game.name)
                    total_fail += len(media_types)
                    prog.advance(task)
                    continue
                if verbose:
                    prog.console.print(f"  [dim]Fetching:[/dim] {escape(game.name)}")
                else:
                    prog.update(task, description=f"[dim]meta · {escape(game.name[:35])}[/dim]")
                _note_unused_ids(client, sys_name, game.name, prog.console)
                if hasattr(client, "wanted_types"):
                    # A source list stops asking once this game's missing
                    # types are all found, so a quota-limited source last
                    # in the list is asked only for what the others lack.
                    client.wanted_types = set(needed[game.name])
                lookups.asked += 1
                try:
                    meta = client.fetch_with_search(game.name, sys_name,
                                                    threshold=match_thresh)
                    _note_source_errors(client, game.name, failed_sources, prog.console)
                    lookups.answered()
                    if not meta:
                        no_match.append(game.name)
                        if verbose:
                            prog.console.print("    [yellow]→ no match on scraper[/yellow]")
                        total_fail += len(media_types)
                        prog.advance(task)
                        continue
                    candidates_map[game.name] = meta
                    if verbose:
                        src = getattr(meta[0], "source", "")
                        ovr = get_game_override(sys_name, game.name)
                        ovr_parts = []
                        if ovr.get("screenscraper_id"):
                            ovr_parts.append(f"ss={ovr['screenscraper_id']}")
                        if ovr.get("thegamesdb_id"):
                            ovr_parts.append(f"tgdb={ovr['thegamesdb_id']}")
                        ovr_note = (
                            f"  [magenta]override: {', '.join(ovr_parts)}[/magenta]"
                            if ovr_parts else ""
                        )
                        prog.console.print("    [green]→ found[/green]" +
                                           (f" [dim]({src})[/dim]" if src else "") +
                                           ovr_note)
                except MetadataError as e:
                    meta_errors[game.name] = str(e)
                    if e.answered:
                        _note_source_errors(e, game.name, failed_sources, prog.console)
                    if verbose:
                        prog.console.print(f"    [red]→ error: {escape(str(e))}[/red]")
                    total_fail += len(media_types)
                    lookups.failed(e, prog.console)
                prog.advance(task)

        # ── Settle which game each one is, and flatten the download jobs ────
        settled, ambiguous = _settle_matches(
            candidates_map, sys_name, match_thresh, do_interactive, skip_ambiguous,
            {g.name: g.description for g in games},
        )
        not_settled: dict[str, str] = {}   # game_name → why its candidates weren't used
        all_jobs: list[tuple[str, str, str]] = []
        pick_jobs: list[tuple[str, str, list]] = []
        for gname, cands in candidates_map.items():
            chosen = settled.get(gname)
            if chosen is None:
                not_settled[gname] = (
                    f"no sure match: the closest is {cands[0].name!r} ({cands[0].match_score:.0%})"
                    if gname in ambiguous else "you chose to skip this game's matches"
                )
                total_fail += len(media_types)
                continue
            if chosen is not cands[0] and hasattr(client, "load_media"):
                # A search gives (all) the media of its best match only.
                client.load_media(chosen)
            lent = borrowed_from(chosen, "wheel") if "wheel" in needed[gname] else ""
            if lent:
                borrow_log[(sys_name, gname)] = lent
                if verbose:
                    console.print(
                        f"  {escape(gname)}: [cyan]wheel logo borrowed from the {lent} version[/cyan] "
                        "[dim](none on this wheel's own entry)[/dim]")
            if pick_media:
                for mt in needed[gname]:
                    slot_cands = chosen.media_candidates.get(mt, [])
                    if slot_cands:
                        pick_jobs.append((gname, mt, slot_cands))
                    else:
                        url = downloader.jobs_for_metadata(
                            gname, chosen, media_types=[mt],
                        )[0][2]
                        all_jobs.append((gname, mt, url))
            else:
                all_jobs.extend(
                    downloader.jobs_for_metadata(
                        gname, chosen, media_types=needed[gname],
                    )
                )

        # Build per-game URL lookup for log/dry-run display.
        jobs_url_map: dict[str, dict[str, str]] = {}
        for _gn, _mt, _url in all_jobs:
            jobs_url_map.setdefault(_gn, {})[_mt] = _url
        for _gn, _mt, _ in pick_jobs:
            jobs_url_map.setdefault(_gn, {})[_mt] = "(candidates)"

        SEP = "  " + "─" * 68

        # ── Phase 2: parallel downloads (auto path) + sequential picker ─────
        total_ok = total_skip = dry_no_url = 0
        all_results: list = []   # DownloadResult objects collected from this run

        if not apply_changes:
            for game in games:
                gname = game.name
                console.print(SEP)
                console.print(f"  [bold]{escape(gname)}[/bold]")
                if gname in meta_errors:
                    console.print(f"    [red]metadata error:[/red] {escape(meta_errors[gname])}")
                    continue
                if gname in no_match:
                    console.print(f"    [yellow]{_nothing_found(client, sys_name, gname)}[/yellow]")
                    continue
                if gname in not_tried:
                    console.print("    [yellow]not looked up, as the run stopped[/yellow]")
                    continue
                if gname in not_settled:
                    console.print(f"    [yellow]{escape(not_settled[gname])}[/yellow]")
                    continue
                for mt in media_types:
                    dest = downloader.media_path(sys_name, gname, mt)
                    url = jobs_url_map.get(gname, {}).get(mt, "")
                    if mt not in needed[gname]:
                        console.print(
                            f"    [dim]{mt:<12}[/dim]  existing      {_have_path(gname, mt)}"
                        )
                        total_skip += 1
                    elif url:
                        console.print(
                            f"    [cyan]{mt:<12}[/cyan]  would download  {dest}"
                        )
                        if mt == "wheel" and (sys_name, gname) in borrow_log:
                            console.print(f"    {'':12}  [dim]logo of the {borrow_log[(sys_name, gname)]} version[/dim]")
                        total_ok += 1
                    else:
                        console.print(
                            f"    [yellow]{mt:<12}[/yellow]  no URL"
                        )
                        dry_no_url += 1
        else:
            if all_jobs:
                with _make_progress(count=True) as prog:
                    task = prog.add_task("Downloading…", total=len(all_jobs))

                    def _on_done(r):
                        nonlocal total_ok, total_skip, total_fail
                        all_results.append(r)
                        if verbose:
                            if r.skipped:
                                prog.console.print(
                                    f"  [dim]existing:[/dim]    {r.game_name} · {r.media_type}"
                                )
                            elif r.success:
                                prog.console.print(
                                    f"  [green]downloaded:[/green]  {r.game_name} · {r.media_type}"
                                    f"\n               {r.path}"
                                )
                                if r.warning:
                                    prog.console.print(f"  [yellow]  ⚠ {r.warning}[/yellow]")
                            elif "No URL" in (r.error or ""):
                                prog.console.print(
                                    f"  [yellow]no URL:[/yellow]      {r.game_name} · {r.media_type}"
                                )
                            else:
                                prog.console.print(
                                    f"  [red]failed:[/red]      {r.game_name} · {r.media_type}"
                                    f"  {r.error}"
                                )
                        if r.skipped:
                            total_skip += 1
                        elif r.success:
                            total_ok += 1
                        else:
                            total_fail += 1
                        prog.advance(task)

                    downloader.download_many(
                        all_jobs, sys_name,
                        overwrite=overwrite,
                        max_workers=workers,
                        on_complete=_on_done,
                    )

            for game_name, mt, cands in pick_jobs:
                dest = downloader.media_path(sys_name, game_name, mt)
                r = downloader.download_with_picker(
                    game_name, sys_name, mt, cands, dest,
                    interactive=not skip_ambiguous,
                    skip_ambiguous=skip_ambiguous,
                    overwrite=overwrite,
                )
                all_results.append(r)
                if r.skipped:
                    total_skip += 1
                elif r.success:
                    total_ok += 1
                else:
                    total_fail += 1

            # Group results by game for the per-game summary.
            results_by_game: dict[str, dict[str, object]] = {}
            for r in all_results:
                results_by_game.setdefault(r.game_name, {})[r.media_type] = r

            for game in games:
                gname = game.name
                console.print(SEP)
                console.print(f"  [bold]{escape(gname)}[/bold]")

                if gname in meta_errors:
                    console.print(f"    [red]metadata error:[/red] {escape(meta_errors[gname])}")
                    download_log_sys[gname] = {mt: "no_metadata" for mt in media_types}
                    continue

                if gname in no_match:
                    console.print(f"    [yellow]{_nothing_found(client, sys_name, gname)}[/yellow]")
                    download_log_sys[gname] = {mt: "no_match" for mt in media_types}
                    continue

                if gname in not_settled:
                    console.print(f"    [yellow]{escape(not_settled[gname])}[/yellow]")
                    download_log_sys[gname] = {mt: "ambiguous" for mt in media_types}
                    continue

                if gname in not_tried:
                    console.print("    [yellow]not looked up, as the run stopped[/yellow]")
                    download_log_sys[gname] = {mt: "aborted" for mt in media_types}
                    continue

                game_results = results_by_game.get(gname, {})
                game_log: dict[str, str] = {}

                for mt in media_types:
                    r = game_results.get(mt)
                    if r is None and mt not in needed[gname]:
                        console.print(
                            f"    [dim]{mt:<12}[/dim]  existing      {_have_path(gname, mt)}"
                        )
                        game_log[mt] = "existing"
                        total_skip += 1
                    elif r is None:
                        console.print(f"    [dim]{mt:<12}[/dim]  —")
                        game_log[mt] = ""
                    elif r.skipped:
                        console.print(
                            f"    [dim]{mt:<12}[/dim]  existing      {r.path}"
                        )
                        game_log[mt] = "existing"
                    elif r.success:
                        console.print(
                            f"    [green]{mt:<12}[/green]  downloaded    {r.path}"
                        )
                        if mt == "wheel" and (sys_name, gname) in borrow_log:
                            console.print(f"    {'':12}  [dim]logo of the {borrow_log[(sys_name, gname)]} version[/dim]")
                        if r.warning:
                            console.print(f"    [yellow]{'':12}  ⚠ {r.warning}[/yellow]")
                        game_log[mt] = "downloaded"
                    elif "No URL" in (r.error or ""):
                        console.print(
                            f"    [yellow]{mt:<12}[/yellow]  no URL        (scraper has no {mt} for this game)"
                        )
                        game_log[mt] = "no_url"
                    else:
                        console.print(
                            f"    [red]{mt:<12}[/red]  failed        {r.error}"
                        )
                        game_log[mt] = "failed"

                download_log_sys[gname] = game_log

        console.print(SEP)
        if not apply_changes:
            # A dry run downloads nothing, so it says what *would* happen.
            console.print(
                f"\n  Would download: [cyan]{total_ok}[/cyan]  "
                f"Existing: [dim]{total_skip}[/dim]  "
                f"No URL: [yellow]{dry_no_url}[/yellow]  "
                f"No match: [yellow]{len(no_match)}[/yellow]  "
                f"Not sure: [yellow]{len(not_settled)}[/yellow]"
                + (f"  Not looked up: [red]{len(not_tried)}[/red]" if not_tried else "")
            )
        else:
            console.print(
                f"\n  Downloaded: [green]{total_ok}[/green]  "
                f"Skipped (existing): [dim]{total_skip}[/dim]  "
                f"No URL: [yellow]{sum(1 for r in all_results if not r.success and not r.skipped and 'No URL' in (r.error or ''))}[/yellow]  "
                f"Failed: [red]{sum(1 for r in all_results if not r.success and not r.skipped and 'No URL' not in (r.error or ''))}[/red]"
                + (f"  Not looked up: [red]{len(not_tried)}[/red]" if not_tried else "")
            )
        # A file its source no longer has is listed, and doesn't fail a whole
        # wheel: it fails again on every run, and the GUI's full refresh would
        # never get past it.
        if any(r.not_saved or (game_filter and not r.success and not r.skipped
                               and "No URL" not in (r.error or "")) for r in all_results):
            _mark_failed()
        _print_source_errors(failed_sources)
        download_log.update(((sys_name, gname), log) for gname, log in download_log_sys.items())

    # Consolidated cross-system summary — listing every game that still
    # has missing media at the very end means a long `--all` run can be
    # checked by reading just the last few lines instead of scrolling
    # back through the whole per-game output above.
    missing_by_game: dict[tuple[str, str], list[str]] = {}
    for game_key, game_log in download_log.items():
        missing = [
            mt for mt in media_types
            if game_log.get(mt) in _NO_MEDIA_RESULT_STATUSES
        ]
        if missing:
            missing_by_game[game_key] = missing
    if missing_by_game:
        console.print(f"\n  {'─' * 68}")
        console.print(f"  [yellow bold]Games with missing media ({len(missing_by_game)}):[/yellow bold]")
        for (sys_name, gname), missing in missing_by_game.items():
            console.print(f"    {escape(f'[{sys_name}] {gname}')}: [yellow]{', '.join(missing)}[/yellow]")
    lookups.finish()

    _auto_export_audit(
        config, systems,
        download_log=download_log or None,
        before_log=before_log or None,
        game_filter=game_filter or None,
        explicit_path=Path(report_csv) if report_csv else None,
        # The automatic export is a post-write audit; a dry run writes
        # nothing, so only an explicit --report is written then.
        auto=apply_changes,
        borrow_log=borrow_log or None,
    )


# ─── launchbox-db ─────────────────────────────────────────────────────────────

@cli.group("launchbox-db")
def launchbox_db_group():
    """The local copy of the LaunchBox Games Database (--source launchbox).

    LaunchBox publishes its whole games database as one Metadata.zip (about
    100 MB, rebuilt daily; no key or account). `update --apply` downloads it
    into ~/.spindoctor/launchbox and indexes it; every lookup is then local.
    """


def _launchbox_paths():
    from . import launchbox as lb
    base = lb.LAUNCHBOX_DIR
    return base / lb.ZIP_NAME, base / lb.INDEX_NAME, base / (lb.ZIP_NAME + ".source")


@launchbox_db_group.command("status")
@click.option("--offline", is_flag=True, help="Don't ask LaunchBox for its current file.")
@click.option("--json", "as_json", is_flag=True, help="Print the local copy's details as JSON. Asks nobody.")
def launchbox_db_status(offline, as_json):
    """Show the local copy, and LaunchBox's current one."""
    from . import launchbox as lb
    from ._net import make_session
    from .backup import format_bytes

    st = lb.local_status()
    if as_json:
        click.echo(json.dumps(st))
        return
    z = st.get("zip")
    console.print(
        f"  Metadata.zip:  {format_bytes(z['size'])}, saved {z['modified']}" if z
        else "  Metadata.zip:  not downloaded (spindoctor launchbox-db update --apply)"
    )
    idx = st.get("index")
    if idx:
        console.print(f"  Index:         {int(idx.get('games', 0)):,} games on "
                      f"{st.get('platforms', 0)} platforms, built {idx.get('built', '?')}")
    elif st.get("index_error"):
        console.print(f"  Index:         [red]unreadable:[/red] {st['index_error']}")
    else:
        console.print("  Index:         none")
    if offline:
        return
    try:
        size, modified = lb.remote_info(make_session())
    except lb.LaunchBoxError as e:
        err_console.print(f"[yellow]{e}[/yellow]")
        return
    console.print(f"  LaunchBox now: {format_bytes(size) if size else '? MB'}, published {modified or '?'}")


@launchbox_db_group.command("update")
@click.option("--force", is_flag=True, help="Download again even when the local copy is current.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Download and index (default: say what would be downloaded).")
def launchbox_db_update(force, apply_changes):
    """Download LaunchBox's Metadata.zip and index it for --source launchbox.

    Downloads only when LaunchBox has published a newer file (or --force),
    then rebuilds the index, which takes a minute or two.
    """
    from . import launchbox as lb
    from ._net import make_session
    from .backup import format_bytes

    zip_path, index_path, stamp_path = _launchbox_paths()
    session = make_session()
    try:
        size, modified = lb.remote_info(session)
    except lb.LaunchBoxError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)
    stamp = f"{size}|{modified}"
    have = stamp_path.read_text(encoding="utf-8").strip() if stamp_path.is_file() else ""
    current = zip_path.is_file() and have == stamp and not force
    stale_index = (not index_path.is_file()
                   or (zip_path.is_file() and zip_path.stat().st_mtime > index_path.stat().st_mtime))
    console.print(f"  LaunchBox Metadata.zip: {format_bytes(size) if size else '? MB'}, "
                  f"published {modified or '?'} ({lb.METADATA_URL})")
    if current:
        console.print("  The local copy is current.")

    if not apply_changes:
        _print_dry_run(False, "Nothing will be downloaded.")
        if not current:
            console.print(f"  Would download it to {zip_path}")
        if not current or stale_index:
            console.print(f"  Would build the index {index_path}")
        return

    if not current:
        with _make_progress(bar=True) as prog:
            task = prog.add_task("Downloading Metadata.zip…", total=size or None)
            lb_bytes = 0

            def _tick(done, total):
                nonlocal lb_bytes
                prog.update(task, completed=done, total=total)
                lb_bytes = done
            try:
                lb.download(session, zip_path, progress=_tick)
            except lb.LaunchBoxError as e:
                err_console.print(f"[red]{e}[/red]")
                sys.exit(1)
        stamp_path.write_text(stamp, encoding="utf-8")
        console.print(f"  [green]✓[/green] Downloaded {format_bytes(lb_bytes)}")
    if current and not stale_index:
        console.print("  [green]✓[/green] Nothing to do.")
        return
    import sqlite3
    import zipfile
    from xml.etree.ElementTree import ParseError

    console.print("  Indexing Metadata.xml (a minute or two)…")
    try:
        games = lb.build_index(zip_path, index_path)
    except (lb.LaunchBoxError, OSError, ParseError, sqlite3.Error, zipfile.BadZipFile) as e:
        err_console.print(f"[red]Indexing failed:[/red] {e}")
        sys.exit(1)
    console.print(f"  [green]✓[/green] {games:,} games indexed into {index_path}")


# ─── fetch-steam-media ────────────────────────────────────────────────────────

_STEAM_MEDIA_TYPES = ("video", "snap", "background", "artwork", "wheel")


@cli.command("fetch-steam-media")
@_single_system_option("--system", "-s", required=True, help="System name.")
@click.option("--game", "-g", required=True,
              help="ROM/game name (exact, no extension).")
@click.option("--steam-id", "steam_id_raw", default=None,
              help="Steam App ID or store URL (e.g. store.steampowered.com/app/1145360/Hades/). "
                   "If omitted, the stored override value for this game is used.")
@click.option("--types", default=",".join(("video", "snap", "background", "artwork")),
              help=f"Comma-separated media types to fetch. Options: {', '.join(_STEAM_MEDIA_TYPES)}. "
                   "Default: video, snap, background, artwork.")
@click.option("--video-index", "video_index", type=int, default=None,
              help="1-based index of the video candidate to download without prompting.")
@click.option("--snap-index", "snap_index", type=int, default=None,
              help="1-based index of the screenshot candidate to download without prompting.")
@click.option("--background-index", "background_index", type=int, default=None,
              help="1-based index of the background candidate to download without prompting.")
@click.option("--artwork-index", "artwork_index", type=int, default=None,
              help="1-based index of the artwork candidate to download without prompting.")
@click.option("--wheel-index", "wheel_index", type=int, default=None,
              help="1-based index of the wheel candidate to download without prompting.")
@click.option("--overwrite", is_flag=True, help="Overwrite existing file.")
@click.option("--output-dir", type=click.Path(), default=None)
@click.option("--hls-quality", "hls_quality",
              type=click.Choice(["best", "1080p", "720p", "480p", "360p"],
                                case_sensitive=False),
              default="best",
              help="Quality for HLS video downloads. 'best' (default) picks the highest "
                   "available. For arcade cabinets 480p is typically sufficient and "
                   "produces files ~10× smaller than 1080p.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit downloads (default: dry-run preview).")
def fetch_steam_media(system, game, steam_id_raw, types,
                      video_index, snap_index, background_index, artwork_index, wheel_index,
                      overwrite, output_dir, hls_quality, apply_changes):
    """Download media for a specific game from the Steam Store.

    Fetches trailer video(s), in-game screenshots, per-game background,
    header artwork, and/or wheel image for a single game using its Steam
    App ID or store URL.  No Steam account or API key is required.  The
    first wheel candidate is the game's transparent Steam library logo
    when Steam has one that shows something; the header banner follows it.

    When index flags (--video-index, --snap-index, --background-index,
    --artwork-index, --wheel-index) are omitted the command runs an
    interactive numbered picker for each requested type — the same picker
    used by fetch-media --pick-media.

    The stored game override (config game-override set … --steam-app-id) is
    used automatically when --steam-id is not passed on the command line.

    \b
    Examples:
      # Interactive — browse and pick candidates:
      spindoctor fetch-steam-media -s "PC Games" -g "Hades" \\
          --steam-id 1145360 --apply

      # Non-interactive — download the 2nd video and 4th screenshot:
      spindoctor fetch-steam-media -s "PC Games" -g "Hades" \\
          --steam-id "https://store.steampowered.com/app/1145360/Hades/" \\
          --video-index 2 --snap-index 4 --apply

      # Types subset — only fetch the video:
      spindoctor fetch-steam-media -s "PC Games" -g "Hades" \\
          --steam-id 1145360 --types video --apply
    """
    from .scraper import MetadataError, SteamClient, extract_steam_app_id
    from .media import MediaDownloader
    from .matcher import pick_media

    # ── resolve App ID ────────────────────────────────────────────────────────
    app_id: Optional[str] = None
    if steam_id_raw:
        app_id = extract_steam_app_id(steam_id_raw)
        if app_id is None:
            err_console.print(
                f"[red]Cannot parse Steam App ID from:[/red] {steam_id_raw!r}\n"
                "Expected a bare numeric ID or a store.steampowered.com/app/<ID>/ URL."
            )
            sys.exit(1)
    else:
        ovr = get_game_override(system, game)
        app_id = ovr.get("steam_app_id")
        if not app_id:
            err_console.print(
                "[red]No Steam App ID.[/red] Pass --steam-id or save one with:\n"
                f"  spindoctor config game-override set {system!r} {game!r} "
                "--steam-app-id <ID>"
            )
            sys.exit(1)

    # ── parse requested types ─────────────────────────────────────────────────
    requested = [t.strip() for t in types.split(",") if t.strip()]
    invalid = [t for t in requested if t not in _STEAM_MEDIA_TYPES]
    if invalid:
        err_console.print(
            f"[red]Unknown type(s):[/red] {', '.join(invalid)}\n"
            f"Valid options: {', '.join(_STEAM_MEDIA_TYPES)}"
        )
        sys.exit(1)

    # ── fetch from Steam ──────────────────────────────────────────────────────
    console.print(f"  Fetching Steam data for App ID [cyan]{app_id}[/cyan]…")
    client = SteamClient()
    try:
        meta = client.fetch_by_app_id(app_id)
    except MetadataError as exc:
        err_console.print(f"[red]Steam fetch failed:[/red] {exc}")
        sys.exit(1)

    if meta is None:
        err_console.print(
            f"[red]App ID {app_id} not found on Steam[/red] — verify the ID at "
            f"store.steampowered.com/app/{app_id}/"
        )
        sys.exit(1)

    console.print(f"  Found: [bold]{meta.name}[/bold]")

    # ── index map — type → provided index flag ────────────────────────────────
    index_flags: dict[str, Optional[int]] = {
        "video":      video_index,
        "snap":       snap_index,
        "background": background_index,
        "artwork":    artwork_index,
        "wheel":      wheel_index,
    }

    _HLS_HEIGHT_MAP = {"best": None, "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}
    hls_max_height: Optional[int] = _HLS_HEIGHT_MAP.get(hls_quality.lower())

    config = _cfg()
    downloader = MediaDownloader(config, output_dir_override=Path(output_dir) if output_dir else None)

    SEP = "  " + "─" * 60

    for mt in requested:
        cands = meta.media_candidates.get(mt, [])
        dest = downloader.media_path(system, game, mt)

        console.print(SEP)
        console.print(f"  [cyan]{mt}[/cyan]  →  {dest}")
        if mt == "wheel":
            # A Steam logo left out as empty, or one that is near black.
            for note in client.notes:
                console.print(f"    [yellow]{escape(note)}[/yellow]")

        if not cands:
            console.print(f"    [yellow]No {mt} candidates available from Steam.[/yellow]")
            continue

        # Resolve which candidate to use.
        idx_flag = index_flags.get(mt)
        if idx_flag is not None:
            # Non-interactive path (GUI / scripted): honor the explicit index.
            if not 1 <= idx_flag <= len(cands):
                err_console.print(
                    f"    [red]--{mt}-index {idx_flag} out of range[/red] "
                    f"(1–{len(cands)})."
                )
                _mark_failed()
                continue
            chosen = cands[idx_flag - 1]
            console.print(f"    Using candidate {idx_flag}: {chosen.url}")
        else:
            # Interactive picker — prints the numbered table + prompts.
            if not apply_changes:
                # Dry-run: just list what's available, no prompt.
                from .scraper import _fmt_duration as _fd
                for i, c in enumerate(cands, 1):
                    label = c.version or c.source_type or c.url
                    dur = f"  {_fd(c.duration_secs)}" if c.duration_secs else ""
                    fmt_hint = ""
                    if mt in ("video", "trailer"):
                        fmt_hint = "  (HLS — full length, needs ffmpeg)" if c.format == "m3u8" else "  (MP4 — may be highlight clip)"
                    console.print(f"    {i}. {label}{dur}{fmt_hint}  [dim]{c.url}[/dim]")
                console.print(
                    f"    [dim]{len(cands)} candidate(s) — "
                    "re-run with --apply to pick and download.[/dim]"
                )
                continue
            chosen = pick_media(
                game, mt, cands, system,
                interactive=True,
                previewer=None,
            )
            if chosen is None:
                console.print("    [dim]Skipped.[/dim]")
                continue

        if not apply_changes:
            console.print(f"    [cyan]would download:[/cyan]  {chosen.url}")
            continue

        replacing = dest.exists()
        if replacing and not overwrite:
            console.print("    [dim]existing — skip (--overwrite to replace)[/dim]")
            continue

        result = downloader.download_to_path(
            dest, chosen.url, label=game, media_type=mt, overwrite=overwrite,
            hls_max_height=hls_max_height if mt in ("video", "trailer") else None,
            listed_secs=chosen.duration_secs,
        )
        if result.success:
            if replacing:
                console.print(f"    [yellow]overwrote:[/yellow]  {dest}")
            else:
                console.print(f"    [green]downloaded:[/green]  {dest}")
            meta_parts: list[str] = []
            sz = result.file_size_bytes or (dest.stat().st_size if dest.exists() else None)
            if sz:
                meta_parts.append(f"{sz / 1_000_000:.1f} MB")
            if result.duration_secs:
                m, s = divmod(int(result.duration_secs), 60)
                meta_parts.append(f"{m}:{s:02d}")
            if meta_parts:
                console.print(f"    [dim]({', '.join(meta_parts)})[/dim]")
            if result.warning:
                console.print(f"    [yellow]⚠ {result.warning}[/yellow]")
        else:
            console.print(f"    [red]failed:[/red]  {result.error}")
            _mark_failed()

    console.print(SEP)
    if not apply_changes:
        console.print(
            "\n  [dim]Dry-run complete — re-run with [bold]--apply[/bold] to commit.[/dim]"
        )


# ─── media add ────────────────────────────────────────────────────────────────

@cli.command("media-add")
@_single_system_option("--system", "-s", required=True, help="System name.")
@click.option("--game", "-g", required=True, help="ROM/game name (no extension).")
@click.option("--type", "media_type", required=True,
              type=click.Choice(MEDIA_TYPES), help="Media type.")
@click.option("--file", "source_file", required=True, type=click.Path(exists=True),
              help="Local file to add.")
@click.option("--move", is_flag=True, help="Move instead of copy.")
@click.option("--overwrite", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually copy/move the file. Without this flag the "
                   "command prints what it would do and exits.")
def media_add(system, game, media_type, source_file, move, overwrite,
              output_dir, apply_changes):
    """Manually add a local media file for a specific game.

    Copies (or moves) the file into the correct HyperSpin Media directory.
    Dry-run by default — re-run with --apply to commit.

    \b
    Example:
      spindoctor media-add --system MAME --game 1942 --type trailer \\
          --file C:\\Downloads\\1942_trailer.mp4 --apply
    """
    config = _checked_cfg()

    from .media import MEDIA_SEARCH_EXTENSIONS, MediaDownloader
    from .placeholders import taken

    formats = MEDIA_SEARCH_EXTENSIONS[media_type]
    if Path(source_file).suffix.lower() not in formats:
        err_console.print(
            f"[red]{escape(Path(source_file).name)} can't be used as {media_type}:[/red] "
            f"pick a {', '.join(formats)} file."
        )
        sys.exit(1)

    out_path = Path(output_dir) if output_dir else None
    downloader = MediaDownloader(config, output_dir_override=out_path)

    if not apply_changes:
        src = Path(source_file)
        dest = downloader.media_path(system, game, media_type)
        if src.suffix.lower() != dest.suffix.lower():
            dest = dest.with_suffix(src.suffix.lower())
        verb = "move" if move else "copy"
        if taken(dest) and not overwrite:
            console.print(
                f"[yellow]Would skip:[/yellow] {dest} already exists "
                f"(pass --overwrite to replace)."
            )
        else:
            console.print(f"Would {verb}: {src} → {dest}")
        console.print("[dim]Dry-run — re-run with --apply to commit.[/dim]")
        return

    result = downloader.add_local_file(
        source_path=Path(source_file),
        game_name=game,
        system_name=system,
        media_type=media_type,
        move=move,
        overwrite=overwrite,
    )

    action = "Moved" if move else "Copied"
    if result.success and not result.skipped:
        console.print(f"[green]✓[/green] {action} → {result.path}")
        if result.warning:
            console.print(f"[yellow]⚠ {escape(result.warning)}[/yellow]")
    elif result.skipped:
        console.print(f"[yellow]Skipped:[/yellow] {result.error}")
    else:
        err_console.print(f"[red]Failed:[/red] {result.error}")
        sys.exit(1)


# ─── media-scan ───────────────────────────────────────────────────────────────

@cli.command("media-scan")
@click.argument("source_dir", type=click.Path(exists=True, file_okay=False),
                required=False)
@_single_system_option("--system", "-s", default=None,
              help="Match against this system's database.")
@click.option("--all", "all_systems", is_flag=True,
              help="Match against every configured system.")
@click.option("--detail", is_flag=True,
              help="Print every file, not just the summary table.")
@click.option("--types", default=None,
              help="Comma-separated subset of media types to consider "
                   "(e.g. 'wheel,snap'). Default: all types.")
@click.option("--no-recursive", is_flag=True,
              help="Scan only the top level of SOURCE_DIR.")
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write a CSV report to this path.")
@click.option("--apply", "apply_import", is_flag=True,
              help="Actually import matched files into HyperSpin slots. "
                   "Without this flag the scan is a dry-run.")
@click.option("--action", type=click.Choice(["copy", "move", "link"]),
              default="copy", show_default=True,
              help="How to import each file when --apply is set.")
@click.option("--overwrite", is_flag=True,
              help="When importing, replace files in already-filled slots "
                   "(also imports the 'replacement' bucket).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Stage imports under this directory instead of writing "
                   "in-place to hyperspin_dir.")
@click.option("--json", "as_json", is_flag=True,
              help="Print only how many files are new, and how many would replace one, as JSON. "
                   "Imports nothing.")
@click.option("--undo", is_flag=True,
              help="Reverse the most recent --apply manifest.")
@click.option("--manifest", "manifest_name", default=None, metavar="FILE", help=_NAMED_RECORD_HELP)
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List existing import manifests and exit.")
@click.option("--verbose", is_flag=True,
              help="Print source → destination path for each file imported.")
def media_scan_cmd(
    source_dir, system, all_systems, detail, types, no_recursive,
    report_csv, apply_import, action, overwrite, output_dir, as_json,
    undo, manifest_name, list_manifests_flag, verbose,
):
    """Audit a folder of local media files against HyperSpin databases.

    \b
    Walks SOURCE_DIR, recognizing files by folder name (Wheels, Snaps,
    Backgrounds, Themes, …) and extension. Each file is matched against
    games in the chosen system's database (its exact name first, then
    with tags left out, then fuzzy) and bucketed as:

    \b
      matched      — game found, slot is empty (importable)
      replacement  — game found, slot already filled
      unmatched    — no game found in the DB
      unknown-type — couldn't determine media type

    \b
    Examples:
      spindoctor media-scan D:\\Downloads\\MAME-pack --system MAME
      spindoctor media-scan D:\\Art --all --detail --report scan.csv
      spindoctor media-scan D:\\Art --system SNES --apply --action copy
      spindoctor media-scan --undo
      spindoctor media-scan --undo --manifest import-20260428_120000.json
      spindoctor media-scan --list-manifests
    """
    from .media_scan import (
        MANIFEST_DIR, find_latest_manifest, import_media,
        list_manifests, match_to_database, merge_reports,
        scan_local_media, undo_import, write_csv_report,
    )

    if manifest_name and not undo:
        raise click.UsageError("--manifest names the run to undo; use it with --undo.")

    config = _cfg()

    # Manifest housekeeping commands don't need a valid config or source.
    if list_manifests_flag:
        manifests = list_manifests()
        if not manifests:
            console.print(f"[dim]No import manifests in {MANIFEST_DIR}[/dim]")
            return
        tbl = Table(box=box.SIMPLE, title="Media-import manifests")
        tbl.add_column("Manifest", style="cyan")
        tbl.add_column("When")
        for m in manifests:
            stamp = m.stem.replace("import-", "").replace("_", " ")
            tbl.add_row(m.name, stamp)
        console.print(tbl)
        return

    if undo:
        manifest = _record_to_undo(manifest_name, MANIFEST_DIR) if manifest_name else find_latest_manifest()
        if not manifest:
            console.print("[yellow]No media-import manifest to undo.[/yellow]")
            return
        _check_undo_record(manifest, "imports", "src", "dest")
        console.print(f"Reverting {manifest.name}")
        from . import genmedia
        if genmedia.is_put_in(manifest):    # its batch can then be put in again
            summary = genmedia.undo_put_in(manifest=manifest)[1]
        else:
            summary = undo_import(manifest)
        console.print(
            f"[green]+[/green] reverted {summary['reverted']} import(s)"
        )
        for line in summary.get("notes", []):
            console.print(f"  [yellow]{escape(line)}[/yellow]")
        for err in summary["errors"]:
            err_console.print(f"  [red]✗[/red] {err}")
        if summary["errors"]:
            sys.exit(1)
        return

    if not source_dir:
        err_console.print(
            "[red]SOURCE_DIR is required (unless using --undo or "
            "--list-manifests).[/red]"
        )
        sys.exit(1)

    _check_config(config)
    resolve = _systems_for_json if as_json else _resolve_systems
    systems = resolve(config, system, all_systems, with_main_menu=True)

    type_filter = None
    if types:
        type_filter = [t.strip() for t in types.split(",") if t.strip()]
        unknown = [t for t in type_filter if t not in MEDIA_TYPES]
        if unknown:
            err_console.print(
                f"[red]Unknown media type(s):[/red] {', '.join(unknown)}"
            )
            sys.exit(1)

    out_path = Path(output_dir) if output_dir else None
    if as_json:
        if apply_import:
            raise click.UsageError("--json only counts; use it without --apply.")
        files = scan_local_media(Path(source_dir), recursive=not no_recursive)
        counted = merge_reports(match_to_database(files, name, config, types=type_filter, output_dir=out_path)
                                for name in systems)
        click.echo(json.dumps({"new": len(counted.matched), "replaces": len(counted.replacement)}))
        return

    console.print(
        f"Scanning [cyan]{source_dir}[/cyan] "
        f"({'recursive' if not no_recursive else 'top-level only'})…"
    )
    files = scan_local_media(Path(source_dir), recursive=not no_recursive)
    console.print(f"  found [cyan]{len(files)}[/cyan] media file(s)")

    per_system_reports = []
    for sys_name in systems:
        rep = match_to_database(
            files, sys_name, config,
            types=type_filter, output_dir=out_path,
        )
        per_system_reports.append((sys_name, rep))

    # Print one summary row per system.
    tbl = Table(box=box.SIMPLE, title="Media-scan summary")
    tbl.add_column("System", style="cyan")
    tbl.add_column("Matched", justify="right", style="green")
    tbl.add_column("Replacement", justify="right", style="yellow")
    tbl.add_column("Unmatched", justify="right")
    tbl.add_column("Unknown type", justify="right", style="dim")
    for sys_name, rep in per_system_reports:
        tbl.add_row(
            sys_name,
            str(len(rep.matched)),
            str(len(rep.replacement)),
            str(len(rep.unmatched)),
            str(len(rep.unknown_type)),
        )
    console.print(tbl)

    combined = merge_reports(r for _, r in per_system_reports)

    if detail:
        for sys_name, rep in per_system_reports:
            if rep.total == 0:
                continue
            console.print(Panel(f" {sys_name} ", style="bold blue"))
            dt = Table(box=box.SIMPLE)
            dt.add_column("Bucket", style="cyan")
            dt.add_column("Type")
            dt.add_column("Source", style="yellow")
            dt.add_column("Game")
            dt.add_column("Score", justify="right")
            for sm in rep.all():
                dt.add_row(
                    sm.bucket,
                    sm.local.media_type or "—",
                    sm.local.path.name,
                    sm.game_name or "—",
                    f"{sm.score:.2f}" if sm.score else "—",
                )
            console.print(dt)

    if report_csv:
        write_csv_report(combined, Path(report_csv))
        console.print(f"\n[dim]CSV report:[/dim] {report_csv}")

    if not apply_import:
        _print_import_preview(combined, action, overwrite)
        return

    if combined.matched or (overwrite and combined.replacement):
        result = import_media(
            combined, config,
            action=action, overwrite=overwrite,
            include_replacements=overwrite,
            output_dir=out_path,
        )
        verb = {"copy": "copied", "move": "moved", "link": "linked"}[action]
        if verbose:
            for src, dest in result.imported:
                console.print(f"  [green]·[/green] {src}\n     → {dest}")
        console.print(
            f"\n[green]✓[/green] {verb} {len(result.imported)} file(s)"
        )
        if result.skipped:
            console.print(
                f"[yellow]⚠[/yellow] skipped {len(result.skipped)}:"
            )
            for src, reason in result.skipped:
                console.print(f"  [dim]·[/dim] {src.name} — {reason}")
        _print_import_videos(result)
        _print_record_error(result)
        if result.manifest_path:
            console.print(
                f"\nManifest: {result.manifest_path.name}\n"
                f"Run [cyan]spindoctor media-scan --undo[/cyan] to revert."
            )
    else:
        console.print(
            "\n[yellow]Nothing to import.[/yellow] "
            "(Pass --overwrite to also import the 'replacement' bucket.)"
        )


def _print_import_preview(report, action: str, overwrite: bool) -> None:
    """Which file would go where, for ``media-scan`` without --apply."""
    verb = {"copy": "copied", "move": "moved", "link": "linked"}[action]
    incoming = [*report.matched, *(report.replacement if overwrite else ())]
    if incoming:
        console.print(f"\n[cyan]{len(incoming)}[/cyan] file(s) would be {verb}:")
    for match in incoming:
        console.print(f"  {escape(match.local.path.name)} → {escape(f'{match.system}: {match.game_name}')}, "
                      f"{match.local.media_type}"
                      + (f", [yellow]replaces {escape(match.target_path.name)}[/yellow]"
                         if match.target_exists and match.target_path else ""))
    if report.replacement and not overwrite:
        console.print(f"\n[yellow]{len(report.replacement)}[/yellow] file(s) would stay out, as their games have "
                      "that media already. Add [cyan]--overwrite[/cyan] to replace it:")
        for match in report.replacement:
            console.print(f"  {escape(match.local.path.name)} → {escape(f'{match.system}: {match.game_name}')}, "
                          f"{match.local.media_type}")
    used = {match.local.path for match in (*report.matched, *report.replacement)}
    for matches, what in ((report.unmatched, "match no game"),
                          (report.unknown_type, "are of a kind that can't be told from their folder (such as Wheels)")):
        names = sorted({match.local.path.name for match in matches if match.local.path not in used}, key=str.lower)
        if names:
            console.print(f"\n[dim]{len(names)} file(s) {what}:[/dim] {escape(', '.join(names))}")
    if incoming:
        console.print(f"\nRe-run with [cyan]--apply[/cyan] to {action} them.")


# ─── check-videos ─────────────────────────────────────────────────────────────

@cli.command("check-videos")
@_single_system_option("--system", "-s", default=None, help="Check this wheel's videos (Media\\<wheel>\\Video).")
@click.option("--all", "all_systems", is_flag=True, help="Check every wheel's videos, the Main Menu's too.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Fix them, keeping each original for --undo (or with --undo, undo). Without this flag, "
                   "only list them.")
@click.option("--undo", is_flag=True, help="Put back the originals the last fix replaced.")
def check_videos(system, all_systems, apply_changes, undo):
    """Find videos HyperSpin shows black, can't play or plays silent, and fix them.

    \b
    HyperSpin's player shows an H.264 video black, with its sound, when its
    header sets constraint_set5, a flag that was reserved in older H.264
    (some scraped videos set it). It can't play an MP4 whose picture isn't
    H.264 (MPEG-4 Part 2, HEVC, AV1 ...), and plays one whose sound isn't
    AAC (MP3, AC-3 ...) silent. A video beside an .flv of its name is left
    out and named, as HyperSpin plays the .flv. Finding them needs no
    ffmpeg.
    --apply fixes them with ffmpeg: it clears the flag with the
    h264_metadata filter and converts the sound to AAC (128 kb/s), with an
    H.264 picture copied, not re-encoded. Any other picture is re-encoded
    to H.264 at a quality that looks the same (x264 CRF 16, preset slow),
    fitted into 1920x1080; that takes a while and uses most of the
    processor. Each original is kept, and --undo --apply puts them back.
    fetch-media, media-add, media-scan --apply and generate-media put-in
    clear the flag in the videos they bring in; fetch-media converts the
    sound of the videos it downloads.

    \b
    Examples:
      spindoctor check-videos --all
      spindoctor check-videos -s "Sony PlayStation Vita" --apply
      spindoctor check-videos --undo --apply
    """
    from . import videoflags
    from .media import _find_ffmpeg

    if undo:
        manifest = videoflags.last_fix()
        if manifest is None:
            console.print("No check-videos --apply to undo.")
            return
        if not apply_changes:
            names = videoflags.fixed_in(manifest)
            console.print(f"{escape(manifest.name)} would put back the original{'s' if len(names) != 1 else ''} "
                          f"of {len(names)} video{'s' if len(names) != 1 else ''}:")
            for path in names:
                console.print(f"  {escape(path.parent.parent.name)} > {escape(path.name)}")
            _print_dry_run(False, "Nothing was changed.")
            return
        done = videoflags.undo_last_fix()
        if done is None:
            console.print("No check-videos --apply to undo.")
            return
        manifest, summary = done
        console.print(f"Put back {summary['reverted']} original video(s) from {escape(manifest.name)}.")
        for line in summary.get("notes", []):
            console.print(f"  [yellow]{escape(line)}[/yellow]")
        for err in summary["errors"]:
            err_console.print(f"  [red]✗[/red] {escape(err)}")
        if summary["errors"]:
            sys.exit(1)
        return
    if not (system or all_systems):
        err_console.print("[red]Specify --system NAME or --all.[/red]")
        sys.exit(1)
    config = _cfg()
    if not config.hyperspin_dir:
        err_console.print("[red]Set hyperspin_dir first[/red] ([cyan]spindoctor config set[/cyan]).")
        sys.exit(1)
    media_dir = Path(config.media_dir)
    folders = videoflags.video_folders(media_dir, None if all_systems else [system])
    if not folders:
        where = media_dir if all_systems else media_dir / system / "Video"
        err_console.print(f"[red]No video folder found:[/red] {escape(str(where))}")
        sys.exit(1)
    scan = videoflags.find_videos(folders)
    black, silent = len(scan.black), len(scan.silent)
    console.print(f"{scan.read:,} video(s) read in {scan.wheels} wheel(s): "
                  + (f"[yellow]{black} HyperSpin shows black[/yellow] (their H.264 header sets constraint_set5)."
                     if black else "none that HyperSpin shows black."))
    for video in scan.black:
        console.print(f"  {escape(video.system)} > {escape(video.path.name)}")
    others = scan.other_by_wheel()
    console.print(f"[yellow]{len(scan.other)} with a picture HyperSpin can't play[/yellow] (it isn't H.264), on "
                  f"{len(others)} wheel(s):" if others else "None with a picture HyperSpin can't play.")
    for wheel, videos in others.items():
        console.print(f"  {escape(wheel)}: {len(videos)}")
        for video in videos:
            console.print(f"    {escape(video.path.name)} ({escape(video.codec)})")
    wheels = scan.silent_by_wheel()
    console.print(f"[yellow]{silent} with sound HyperSpin can't play[/yellow] (it plays them silent: their sound "
                  f"isn't AAC), on {len(wheels)} wheel(s):" if silent else "None with sound HyperSpin can't play.")
    for wheel, videos in wheels.items():
        console.print(f"  {escape(wheel)}: {len(videos)}")
        for video in videos:
            console.print(f"    {escape(video.path.name)} ({escape(video.codec)})")
    if scan.unplayed:
        console.print(f"{len(scan.unplayed)} video(s) not checked: HyperSpin plays the .flv of the same name "
                      "instead.")
        for video in scan.unplayed:
            console.print(f"  {escape(video.system)} > {escape(video.path.name)}")
    if not (black or others or silent):
        return
    if not apply_changes:
        _print_dry_run(False, "Nothing was changed.")
        return
    ffmpeg, ffprobe = _find_ffmpeg(getattr(config, "ffmpeg_path", "") or "")
    if not (ffmpeg and ffprobe):
        err_console.print("[red]ffmpeg not found.[/red] Put ffmpeg.exe and ffprobe.exe next to spindoctor.exe, "
                          "or set ffmpeg_path (spindoctor config set ffmpeg_path <path to ffmpeg.exe>).")
        sys.exit(1)
    fix = videoflags.fix_videos(
        config, scan, ffmpeg, ffprobe,
        on_encode=lambda n, count, path: console.print(
            f"({n}/{count}) Re-encoding {escape(path.parent.parent.name)} > {escape(path.name)} …"))
    converted, encoded = len(fix.converted), len(fix.encoded)
    if not (converted or encoded):
        how = "streams copied, nothing re-encoded"
    else:
        how = ("the picture copied, not re-encoded" if not encoded
               else "the picture re-encoded to H.264" if encoded == len(fix.fixed)
               else f"the picture of {encoded} re-encoded to H.264, the others' copied")
        if converted:
            how += ("; the sound converted to AAC" if converted == len(fix.fixed)
                    else f"; the sound of {converted} converted to AAC")
    console.print(f"[green]Fixed {len(fix.fixed)} video(s)[/green] ({how}).")
    for path, why in fix.failed:
        console.print(f"  [yellow]not fixed:[/yellow] {escape(path.name)}: {escape(why)}")
    _print_record_error(fix.import_result)
    if fix.fixed:
        console.print("[cyan]spindoctor check-videos --undo --apply[/cyan] puts the originals back.")
    if fix.failed:
        sys.exit(1)


# ─── generate-media ───────────────────────────────────────────────────────────

# The title styles (titleart.STYLES), written out so the CLI loads without it.
TITLE_STYLES = ("chrome", "gold", "white", "lcd", "led", "vfd", "neon")
_GEN_WHEELS_HELP = "Wheel (repeatable)."
_GEN_GAMES_HELP = "Only these games, by name or title (* and ? wildcards). Repeatable."
_GEN_STAGE_HELP = ("Staging folder (default: <output_dir>/generated-media, else "
                   "~/.spindoctor/generated-media).")


def _gen_wheel_options(func):
    func = click.option("--game", "-g", "games", multiple=True, help=_GEN_GAMES_HELP)(func)
    func = click.option("--all", "all_systems", is_flag=True,
                        help="Every wheel on the Main Menu except Custom Wheels.")(func)
    return click.option("--system", "-s", "systems", multiple=True, help=_GEN_WHEELS_HELP)(func)


def _gen_config() -> Config:
    config = _cfg()
    if not config.hyperspin_dir:
        err_console.print("[red]Set hyperspin_dir first[/red] ([cyan]spindoctor config set[/cyan]).")
        sys.exit(1)
    return config


def _gen_states(config: Config, systems, all_systems: bool) -> list:
    """The wheels' :class:`genmedia.WheelState`; exits on a bad selection."""
    from . import genmedia

    try:
        wheels = genmedia.resolve_wheels(config, systems, all_systems)
    except genmedia.GenMediaError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    return [genmedia.wheel_state(config, w) for w in wheels]


def _gen_unmatched(states, games) -> None:
    """Name every ``--game`` that fits no game on the wheels (*states*), so a
    mistyped or left-over name doesn't read as "nothing is missing"."""
    from . import genmedia

    read = [s for s in states if not s.problem]
    if not read:
        return
    where = escape(read[0].system) if len(read) == 1 else "the wheels picked"
    for name in genmedia.unmatched(((g.name, g.title) for s in read for g in s.games), games):
        err_console.print(f"[yellow]No game matching \"{escape(name)}\" on {where}.[/yellow] Check the name.")


def _gen_print_left_out(plan, verbose: bool = False) -> None:
    """Why files of *plan* stay in staging: each file, or one line per reason
    when they are many."""
    if verbose or len(plan) <= 10:
        for p in plan:
            console.print(f"  [dim]left out: {escape(p.item.system)} > {escape(p.item.title)}: {escape(p.why)}[/dim]")
        return
    reasons: dict = {}
    for p in plan:
        reasons[p.why] = reasons.get(p.why, 0) + 1
    ranked = sorted(reasons.items(), key=lambda r: -r[1])
    for why, n in ranked[:10]:
        console.print(f"  [dim]left out: {n} file(s): {escape(why)}[/dim]")
    if len(ranked) > 10:
        console.print(f"  [dim]left out: {sum(n for _why, n in ranked[10:])} more, for other reasons "
                      "(--verbose lists them).[/dim]")


def _gen_print_replaced(plan) -> None:
    """How many files of the user's own ``--overwrite`` replaces."""
    from . import genmedia

    n = len(genmedia.replaced_media(plan))
    if n:
        console.print(f"[yellow]{n} of them replace{'s' if n == 1 else ''} a file that is there now[/yellow] "
                      "(kept: undo puts it back).")


def _gen_bad_video(game) -> str:
    """For a game whose video place holds a file with no video or picture in
    it, that file and what it holds (marked up), else ""."""
    if game is None or game.video != "broken":
        return ""
    name, holds = game.broken["video"]
    return f"  [yellow]{escape(name)} there holds no video or picture ({escape(holds)})[/yellow]"


def _print_record_error(result) -> None:
    """Warn when an import went on although its undo record couldn't be saved."""
    if result is not None and result.record_error:
        console.print(f"[yellow]Warning:[/yellow] {escape(result.record_error)}")


def _print_import_videos(result) -> None:
    """Videos an import cleared the H.264 flag HyperSpin shows black in, and
    the ones it couldn't."""
    if result is None:
        return
    if result.videos_cleared:
        n = len(result.videos_cleared)
        console.print(f"Cleared the H.264 flag HyperSpin shows black in {n} video{'s' if n != 1 else ''} "
                      "(streams copied, nothing re-encoded).")
    for warning in result.video_warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}")


def _gen_print_stills(plan, result=None, names: bool = True) -> None:
    """Videos for games whose video place holds a still (``PutIn.stills``):
    without --overwrite the still stays beside the video, and this says so;
    with it, the still goes, kept for undo.  *plan*: a dry run's, or with
    *result* a put-in's (only the files that went in count).  *names* lists
    the games, for callers that didn't list the files."""
    if result is not None:
        went = {target for _src, target in result.imported}
        plan = [p for p in plan if p.target in went]
    beside = [p for p in plan if p.stills and p.action == "new"]
    over = [p for p in plan if p.stills and p.action == "replace"]
    if beside and result is None:
        console.print(f"[yellow]{len(beside)} video(s) go in beside a still the game has, which stays there.[/yellow] "
                      "With --overwrite the video replaces it (kept for undo).")
    elif beside:
        console.print(f"[yellow]{len(beside)} video(s) went in beside a still the game has, which stayed "
                      "there.[/yellow] To replace those stills: [cyan]spindoctor generate-media undo --apply[/cyan], "
                      "then put in again with --overwrite.")
    if over and result is None:
        console.print(f"{len(over)} video(s) replace a still the game has (kept for undo).")
    elif result is not None and result.also_replaced:
        console.print(f"{len(result.also_replaced)} still(s) taken out for the videos that replace them "
                      "(kept: undo puts them back).")
    for p in (beside + over)[:10] if names else ():
        console.print(f"  {escape(p.item.system)} > {escape(p.item.title)}: "
                      f"{escape(', '.join(s.name for s in p.stills))}")
    if names and len(beside + over) > 10:
        console.print(f"  … and {len(beside + over) - 10} more.")
    for path, why in result.left_beside if result is not None else ():
        console.print(f"  [yellow]still there:[/yellow] {escape(path.name)} couldn't be taken out: {escape(why)}")


def _gen_staged(stage, errors: list, *, config: Optional[Config] = None, put_in: bool = False,
                overwrite: bool = False) -> None:
    """What was staged, and what to do with it; with *put_in*, put it in
    (as ``put-in --apply``: only empty places, and ``undo`` takes it out)."""
    for line in errors[:20]:
        err_console.print(f"[red]{escape(line)}[/red]")
    if len(errors) > 20:
        err_console.print(f"[red]… and {len(errors) - 20} more.[/red]")
    if errors:
        _mark_failed()
    if not stage.items:
        shutil.rmtree(stage.folder, ignore_errors=True)
        console.print("Nothing was made.")
        return
    where = "staged in" if put_in and config is not None else "waiting in"
    console.print(f"\n[green]{len(stage.items)} file(s) made[/green], {where} {escape(str(stage.folder))}")
    console.print(f"Look at them: {escape(str(stage.folder / 'review.html'))}")
    if not (put_in and config is not None):
        console.print(f"Then: [cyan]spindoctor generate-media put-in \"{escape(stage.name)}\" --apply[/cyan]")
        return
    from . import genmedia

    try:
        plan = genmedia.plan_put_in(config, stage, overwrite=overwrite, waiting=True)
        result = genmedia.put_in(config, stage, plan, overwrite=overwrite)
    except (genmedia.GenMediaError, OSError) as exc:
        err_console.print(f"[red]Not put in: {escape(str(exc))}[/red]")
        console.print(f"Put it in later: [cyan]spindoctor generate-media put-in \"{escape(stage.name)}\" --apply[/cyan]")
        sys.exit(1)
    left = [p for p in plan if p.action == "skip"]
    console.print(f"[green]{len(result.imported)} file(s) put in[/green]"
                  + (f", {len(left)} left out" if left else "") + ".")
    _gen_print_left_out(left)
    for path, why in result.skipped:
        console.print(f"  [yellow]left out:[/yellow] {escape(path.name)}: {escape(why)}")
        _mark_failed()
    _gen_print_stills(plan, result)
    _print_import_videos(result)
    _print_record_error(result)
    if result.manifest_path:
        console.print("[cyan]spindoctor generate-media undo --apply[/cyan] takes them out again.")


def _gen_print_copies(plan, verbose: bool) -> None:
    """What ``record`` copies instead of launching: later disks, sides and
    tapes that get their first part's video or still (and the ones left out)."""
    from ._utils import format_bytes

    if plan.copies:
        size = 0
        for c in plan.copies:
            try:
                size += c.file.stat().st_size
            except OSError:
                pass
        console.print(f"{len(plan.copies)} game(s) are a later disk, side or tape of a game whose first part has a "
                      f"video or still, so that is copied to them ({format_bytes(size)}) instead: launched alone, "
                      "they show little of the game. --no-copy records them.")
        for c in plan.copies if verbose or len(plan.copies) <= 20 else ():
            console.print(f"  {escape(c.game.system)} > {escape(c.game.name)}  "
                          f"[dim]uses {escape(c.source.name)}'s {c.media}[/dim]")
    if plan.left_parts:
        console.print(f"[dim]{plan.left_parts} later disk(s), side(s) or tape(s) are left out: they have a still "
                      "and their first part has no more than that (--no-copy records them).[/dim]")


def _gen_copy_parts(stage, copies) -> list:
    """Stage *copies* (:func:`genmedia.make_part_copies`) with a progress bar;
    returns what went wrong."""
    from . import genmedia

    with _make_progress(count=True) as prog:
        task = prog.add_task("Copying…", total=len(copies))
        return genmedia.make_part_copies(
            stage, copies, progress=lambda n, _total, title: prog.update(task, completed=n,
                                                                       description=escape(title[:40])))


@cli.group("generate-media")
def generate_media_group():
    """Make the wheel pictures, videos and screenshots a wheel is missing.

    Works without internet: titles are drawn with a font on this PC, and
    videos are recorded from the games themselves. Nothing goes into
    HyperSpin's media before `put-in`, which fills only empty places and can
    be undone.

    \b
    1. list             what each wheel is missing
    2. wheel-pictures   draw titles (or reuse a picture already on the PC)
       record           launch games and record a video or a screenshot
       placeholders     "No video found" for games with nothing
       menu-video       a wheel's Main Menu video, from its own game videos
       launch-screens   RocketLauncher launch screens, from each game's own media
    3. put-in           copy a staged batch into HyperSpin's media
       undo             take the last batch out again
    """


@generate_media_group.command("list")
@_gen_wheel_options
@click.option("--details", is_flag=True, help="List the games, not only the counts.")
@click.option("--json", "as_json", is_flag=True, help="Print it as JSON.")
@click.option("--csv", "csv_path", type=click.Path(dir_okay=False), default=None, help="Write one line per game.")
def generate_media_list(systems, all_systems, games, details, as_json, csv_path):
    """Show what each wheel is missing, judged the way HyperSpin looks for it.

    \b
    Wheel picture: none, or only a title SpinDoctor drew.
    Video:         none, only a still picture, only a placeholder, or the
                   parent game's (which HyperSpin plays, so it isn't missing).
    Bad:           a file is there but holds no picture or video (empty,
                   or text such as a scraper's NOMEDIA): it shows nothing.
    Hidden:        not on the wheel, because it lists only games with a picture.
    From disk:     no video, but a later disk, side or tape of a game whose
                   first part has one, which record copies to it.

    Places with a file made and waiting in staging (not put in yet) are
    counted too, with the command that puts them in.
    """
    from . import genmedia

    config = _gen_config()
    states = _gen_states(config, systems, all_systems)
    _gen_unmatched(states, games)
    rows = [g for s in states for g in genmedia.matching(s.games, games)]
    lacking = [g for g in rows if g.wheel != "yes" or g.video not in ("yes", "parent")]
    staged = genmedia.waiting_files(genmedia.stage_root(config))
    wheel_of = {s.system: s for s in states}

    def part_source(g):
        """The first part (disk, side, tape) whose video or still ``record`` copies to *g*, if any."""
        source = wheel_of[g.system].from_part(g)
        return source if genmedia.takes_part_video(g, source) else None

    def from_part(g) -> str:
        return part_source(g).name if part_source(g) else ""

    def waiting(g, slot: str) -> str:
        """The batch with a file waiting for *g*'s *slot*, if that place lacks one."""
        if (g.wheel == "yes") if slot == "wheel" else (g.video in ("yes", "parent")):
            return ""
        return staged.get((g.system.lower(), g.name.lower(), slot), "")

    def bad_files(g) -> str:
        """The files *g* has that hold no picture or video, and what they hold."""
        return "; ".join(f"{name}: {holds}" for name, holds in g.broken.values())

    if csv_path:
        _write_dict_csv(Path(csv_path), ["system", "name", "title", "wheel", "video", "hidden", "waiting",
                                         "from_part", "bad_files"],
                        [{"system": g.system, "name": g.name, "title": g.title, "wheel": g.wheel,
                          "video": g.video, "hidden": g.hidden,
                          "waiting": " ".join(s for s in ("wheel", "video") if waiting(g, s)),
                          "from_part": from_part(g), "bad_files": bad_files(g)} for g in lacking])
    if as_json:
        click.echo(json.dumps([{
            "system": s.system, "problem": s.problem, "video_problem": s.video_problem,
            "wheels_only": s.wheels_only,
            "games": [{"name": g.name, "title": g.title, "wheel": g.wheel, "video": g.video,
                       "hidden": g.hidden, "waiting": {"wheel": waiting(g, "wheel"), "video": waiting(g, "video")},
                       "from_part": from_part(g),
                       "bad_files": {slot: {"file": name, "holds": holds}
                                     for slot, (name, holds) in g.broken.items()}}
                      for g in genmedia.matching(s.games, games)],
        } for s in states], indent=2))
        return
    heads = ("Games", "No pic", "Hidden", "Drawn", "No video", "Still", "Placeh.", "Bad pic", "Bad video")
    counted = [[len(s.games), s.count(wheel="no"), s.hidden, s.count(wheel="drawn"),
                s.count(video="no"), s.count(video="still"), s.count(video="placeholder"),
                s.count(wheel="broken"), s.count(video="broken")] for s in states]
    total = [sum(column) for column in zip(*counted)]
    # Of those without a video, the later disks, sides and tapes whose first part has one (record copies it).
    heads += ("From disk",)
    for s, counts in zip(states, counted):
        counts.append(sum(1 for g in s.games if part_source(g)))
    total.append(sum(counts[-1] for counts in counted))
    # What no wheel has needs no column, and fixed columns fit a narrow window.
    shown = [i for i, n in enumerate(total) if n or i in (0, 1, 4)]
    width = min(40, max(len(name) for name in ["Wheel"] + [s.system for s in states]))

    def line(name, values, style=""):
        text = f"{name[:width]:<{width}}" + "".join(f"{v:>10}" for v in values)
        console.print(f"[{style}]{escape(text)}[/{style}]" if style else escape(text), highlight=False)

    line("Wheel", [heads[i] for i in shown], "bold")
    complete = 0
    for s, counts in zip(states, counted):
        if len(states) > 1 and not s.problem and not any(counts[1:]):
            complete += 1
            continue
        line(s.system, [f"{counts[i]:,}" if counts[i] else "-" for i in shown])
    if len(states) > 1:
        line("Total", [f"{total[i]:,}" for i in shown], "bold")
    console.print("[dim]No pic: no wheel picture. Hidden: not on the wheel because of that. "
                  "Still: a picture instead of a video.[/dim]")
    if total[7] or total[8]:
        console.print("[dim]Bad: a file is there that holds no picture or video (empty, or text such as "
                      "NOMEDIA), so HyperSpin shows nothing; --details names it, and put-in replaces it.[/dim]")
    if complete:
        console.print(f"[dim]{complete} wheel(s) are missing nothing.[/dim]")
    if total[-1]:
        console.print("[dim]From disk: no video, but a later disk, side or tape of a game whose first part has one: "
                      "generate-media record copies that to it instead of launching it.[/dim]")
    pictures = sum(1 for g in lacking if waiting(g, "wheel"))
    videos = sum(1 for g in lacking if waiting(g, "video"))
    if pictures or videos:
        batches = {waiting(g, s) for g in lacking for s in ("wheel", "video")} - {""}
        console.print(f"[cyan]Made and waiting in staging, not put in yet:[/cyan] {pictures:,} wheel picture(s) and "
                      f"{videos:,} video(s) or still(s), in {len(batches)} batch(es). "
                      "[cyan]spindoctor generate-media put-in --all --apply[/cyan] puts them in.")
    for s in states:
        for why in filter(None, (s.problem, s.video_problem)):
            console.print(f"[yellow]{escape(s.system)}:[/yellow] {escape(why)}")
    if details:
        said = {"no": "none", "drawn": "drawn", "still": "still only", "placeholder": "placeholder"}
        for g in lacking:
            parts = []
            for slot, what, state in (("wheel", "wheel picture", g.wheel), ("video", "video", g.video)):
                if state == "broken":
                    name, holds = g.broken[slot]
                    parts.append(f"{what}: {name} holds none ({holds})")
                elif state not in ("yes", "parent"):
                    parts.append(f"{what}: {said[state]}")
            if g.hidden:
                parts.append("hidden")
            source = part_source(g)
            if source:
                parts.append(f"record copies {source.name}'s {'video' if source.video == 'yes' else 'still'}")
            ready = [what for slot, what in (("wheel", "wheel picture"), ("video", "video")) if waiting(g, slot)]
            if ready:
                parts.append("waiting in staging: " + ", ".join(ready))
            console.print(f"{escape(g.system)} > {escape(g.title)} [dim]({escape(g.name)})[/dim]  {'; '.join(parts)}")
    if len(states) == 1 and not states[0].problem and config.rocketlauncher_dir:
        from .audit import audit_system

        extra = audit_system(states[0].system, config, check_media_flag=False, fuzzy=False,
                             check_mame_controls=False).roms_not_in_db
        if extra:
            console.print(f"{extra} game file(s) aren't on the wheel's list: "
                          f"[cyan]spindoctor update-db --system \"{escape(states[0].system)}\"[/cyan] shows them.")


def _parse_size(_ctx, _param, value):
    if not value:
        return None
    match = re.fullmatch(r"(\d{2,4})[xX](\d{2,4})", value.strip())
    if not match:
        raise click.BadParameter("use WIDTHxHEIGHT, like 400x175")
    return int(match.group(1)), int(match.group(2))


def _parse_video_size(ctx, param, value):
    """``--size`` of a video: even numbers (H.264's color format halves them), 160x120 up to 3840x2160."""
    from .clips import valid_video_size

    size = _parse_size(ctx, param, value)
    if size is None:
        return None
    if not valid_video_size(size):
        raise click.BadParameter("use even numbers from 160x120 to 3840x2160, like 1280x720")
    return size


def _parse_record_size(ctx, param, value):
    """``record --size``: a video size no larger than 1280x960, as a game is recorded at most 1280 wide."""
    from .clips import LARGEST_CLIP, valid_video_size

    size = _parse_video_size(ctx, param, value)
    if size is not None and not valid_video_size(size, LARGEST_CLIP):
        raise click.BadParameter("use at most {}x{}: a game is recorded at most {} wide, so a larger clip "
                                 "would only be stretched".format(*LARGEST_CLIP, LARGEST_CLIP[0]))
    return size


@generate_media_group.command("wheel-pictures")
@_gen_wheel_options
@click.option("--style", type=click.Choice(TITLE_STYLES), default="chrome", show_default=True,
              help="Letter colors. lcd, led, vfd and neon look like a lit display; led, vfd and neon glow.")
@click.option("--font", default=None,
              help="A .ttf or .otf file, or the name of one installed on this PC, like bahnschrift or impact "
                   "(default: a bold font from this PC).")
@click.option("--colors", default=None, metavar="TOP,MIDDLE,BOTTOM",
              help="Your own letter colors, top to bottom, as #rrggbb (instead of the style's).")
@click.option("--effect", type=click.Choice(["shadow", "glow", "flat"]), default=None,
              help="Round the letters: a dark shadow, a glow, or nothing but their edge (default: the style's).")
@click.option("--glow-color", default=None, metavar="#RRGGBB",
              help="The glow's color (default: the style's glow, else its middle color).")
@click.option("--size", callback=_parse_size, default=None, metavar="WIDTHxHEIGHT",
              help="Picture size (default: the usual size of that wheel's pictures, else 400x175).")
@click.option("--letters", type=click.Choice(["even", "each"]), default="even", show_default=True,
              help="even: the titles drawn for one wheel get one letter size, the size most of them fit "
                   "(only the longest go smaller), so they look alike. The pictures keep that size, and "
                   "titles drawn for the wheel later get it too; --redraw of all of them works out a new one. "
                   "each: every title as large as its picture allows.")
@click.option("--show-hidden", is_flag=True,
              help="Also games the wheel hides for having no picture: they appear once they have one.")
@click.option("--redraw", is_flag=True, help="Draw titles again that SpinDoctor drew earlier.")
@click.option("--no-copy", is_flag=True,
              help="Always draw: don't reuse the parent's picture, a misnamed one or another wheel's.")
@click.option("--count", type=click.IntRange(1), default=None, help="At most this many pictures.")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--verbose", "-v", is_flag=True, help="List every game.")
@click.option("--overwrite", is_flag=True,
              help="Also replace media the games already have (with --put-in, or later with put-in --overwrite). The old files are kept, and undo puts them back.")
@click.option("--put-in", "put_in_after", is_flag=True,
              help="Put the batch into HyperSpin's media when it is made, as put-in --apply: only empty "
                   "places (or stand-ins), and generate-media undo takes it out.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Make the pictures, in a staging folder. Without it, only list them.")
def generate_media_wheel(systems, all_systems, games, style, font, colors, effect, glow_color, size, letters,
                         show_hidden, redraw, no_copy,
                         count, stage_dir, verbose, overwrite, put_in_after, apply_changes):
    """Make wheel pictures for games that have none.

    A picture already on the PC is reused when it is clearly the game's: its
    parent's, one saved under nearly the same name, or the same game on
    another wheel (same name, year and maker). Otherwise the title is drawn.
    Drawn titles stay listed as missing, so a real logo replaces them.
    """
    from . import genmedia, titleart

    try:
        font_path = titleart.find_font(font) if font else None
        palette = [titleart.parse_color(c) for c in colors.split(",")] if colors else None
        if palette is not None and len(palette) != 3:
            raise titleart.TitleArtError("--colors takes three colors: top, middle and bottom.")
        glow = titleart.parse_color(glow_color) if glow_color else None
    except titleart.TitleArtError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(2)
    config = _gen_config()
    states = _gen_states(config, systems, all_systems)
    _gen_unmatched(states, games)
    local = None if no_copy else genmedia.LocalPictures(config)
    jobs, hidden, drawn_before, have = [], 0, 0, 0
    for s in states:
        if s.problem:
            console.print(f"[yellow]{escape(s.system)}:[/yellow] {escape(s.problem)}")
            continue
        more, left = genmedia.plan_wheel_pictures(s, games=games, show_hidden=show_hidden, redraw=redraw,
                                                  local=local, overwrite=overwrite)
        jobs += more
        hidden += left
        if not (redraw or overwrite):
            drawn_before += sum(1 for g in genmedia.matching(s.games, games) if g.wheel == "drawn")
        have += sum(1 for g in genmedia.matching(s.games, games) if g.wheel == "yes")
    jobs = jobs[:count] if count else jobs
    copied = sum(1 for j in jobs if j.source)
    console.print(f"{len(jobs)} wheel picture(s) to make: {len(jobs) - copied} drawn, {copied} already on this PC.")
    kept: dict[str, float] = {}
    drawing = {j.game.system for j in jobs if not j.source}
    for s in states if letters == "even" else ():
        if s.problem or s.system not in drawing:
            continue
        letter, stay = genmedia.kept_letter(s, jobs)
        if letter is not None:
            kept[s.system] = letter
            console.print(f"{escape(s.system)}: letters as tall as its {stay} title(s) drawn before "
                          f"({letter * 100:.1f} % of the picture's height).")
        elif stay:
            console.print(f"[yellow]{escape(s.system)}:[/yellow] its {stay} title(s) drawn before don't say "
                          "their letter size (drawn by an older SpinDoctor), so these get a size of their own; "
                          "--redraw draws them all again at one size.")
    if drawn_before:
        console.print(f"{drawn_before} game(s) keep the title SpinDoctor drew before: --redraw draws them again "
                      "(GUI: \"Draw again the titles SpinDoctor drew before\").")
    if have and not (jobs or overwrite):
        console.print(f"{have} game(s) have a picture already: --overwrite makes another (GUI: \"Replace media the "
                      "games already have\", for a Main Menu logo).")
    if font_path is not None and titleart.pillow_available():
        lacking = sum(1 for j in jobs if not j.source and titleart.lacks_letters(font_path, j.game.title.upper()))
        if lacking:
            console.print(f"{lacking} title(s) have letters {escape(font_path.name)} doesn't: where another font "
                          "on this PC has them, it draws those titles.")
    if hidden:
        console.print(f"[dim]{hidden} game(s) stay hidden: their wheel lists only games with a picture. "
                      "--show-hidden makes theirs too, which puts them on the wheel.[/dim]")
    for job in jobs if verbose or (len(jobs) <= 20 and not apply_changes) else ():
        note = f"  [dim]{escape(job.note)}[/dim]" if job.note else ""
        console.print(f"  {escape(job.game.system)} > {escape(job.game.title)}{note}")
    if not jobs:
        return
    if not apply_changes:
        _print_dry_run(False, "No pictures were made.")
        return
    stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""), "wheel pictures")
    with _make_progress(count=True) as prog:
        task = prog.add_task("Drawing…", total=len(jobs))
        errors = genmedia.make_wheel_pictures(
            stage, jobs, style=style, size=size, font=font_path, config=config, colors=palette,
            effect=effect or "style", glow_color=glow, letters=letters, kept=kept,
            progress=lambda n, _total, title: prog.update(task, completed=n, description=escape(title[:40])))
    stage.finish()
    _gen_staged(stage, errors, config=config, put_in=put_in_after, overwrite=overwrite)
    if errors and not stage.items and not titleart.pillow_available():
        sys.exit(1)


@generate_media_group.command("record")
@click.option("--system", "-s", "systems", multiple=True, help=_GEN_WHEELS_HELP)
@click.option("--game", "-g", "games", multiple=True, help=_GEN_GAMES_HELP)
@click.option("--count", type=click.IntRange(1), default=None, help="At most this many games.")
@click.option("--seconds", type=click.IntRange(5, 600), default=35, show_default=True,
              help="Length of the recording.")
@click.option("--wait", type=click.IntRange(1, 600), default=20, show_default=True,
              help="Seconds a game runs before recording may start.")
@click.option("--settle", type=click.IntRange(0, 600), default=40, show_default=True,
              help="Seconds more to wait for a moving picture before recording anyway (0 = record at once). "
                   "With --screenshots, for a picture that isn't black or nearly black (it needn't move); "
                   "a still that is nearly black even then isn't saved (0 = take it at once, as it is).")
@click.option("--minutes", type=click.IntRange(0), default=30, show_default=True,
              help="Start no new game after this many minutes (0 = no limit). --resume carries on.")
@click.option("--stop-after-failures", type=click.IntRange(0), default=5, show_default=True,
              help="Stop the run after this many games in a row didn't start (RocketLauncher closed or "
                   "showed an error before any picture), since the emulator is then most likely failing "
                   "for every game (0 = never). --resume carries on.")
@click.option("--screenshots", is_flag=True, help="Take a still picture only, for games with no video and no still.")
@click.option("--skip-stills", is_flag=True,
              help="Leave out games that already show a still in the video's place: only games with nothing.")
@click.option("--no-sound", is_flag=True, help="Don't record the PC's sound.")
@click.option("--crop", type=click.Choice(["auto", "4:3", "full"]), default="auto", show_default=True,
              help="auto drops black bars; 4:3 keeps the middle; full keeps everything.")
@click.option("--size", callback=_parse_record_size, default=None, metavar="WIDTHxHEIGHT",
              help="The box each clip and still is fitted into, keeping the game's shape (default: 640x480, "
                   "the size of most HyperSpin videos). 1280x720 for a theme with a large 16:9 video box: a "
                   "16:9 game comes out 1280x720, a 4:3 one 960x720. At most 1280x960, as a game is recorded "
                   "at most 1280 wide. --resume keeps the run's own.")
@click.option("--press", "presses", multiple=True, metavar="SECONDS:KEY|SECONDS:Click@X%,Y%",
              help="Press a key this long after each game's window opens, like 3:Enter for Start, "
                   "or 2:Left+R for keys held together. Or click a point of the game's window, in "
                   "percent across and down, like 30:Click@50%,75% (a tap on a DS, 3DS or Vita touch "
                   "screen; RightClick@ for the right button). Repeatable.")
@click.option("--play", "play", multiple=True, metavar="KEYS",
              help="Keys to press at random while waiting and recording, like \"Up Down Left Right A B\" "
                   "(Left+A holds keys together; Click@50%,75% clicks in the game's window), for games "
                   "that sit still until someone plays (after any --press keys).")
@click.option("--keys-file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="A text file of games' own keys: one game per line, its name or title, then --press "
                   "and --play as here. Those games get theirs instead of the run's.")
@click.option("--show-hidden", is_flag=True, help="Also games the wheel hides for having no picture.")
@click.option("--no-copy", is_flag=True,
              help="Launch later disks, sides and tapes too: don't give them a copy of the first part's "
                   "video (or still).")
@click.option("--cleanup", "cleanup_mode", type=click.Choice(["report", "remove", "off"]), default=None,
              help="Files the games create, as in `spindoctor test`. Default: test_cleanup (report).")
@click.option("--resume", is_flag=True, help="Carry on the newest recording that didn't finish.")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--verbose", "-v", is_flag=True, help="List every picked game.")
@click.option("--yes", "-y", is_flag=True, help="Don't ask before starting.")
@click.option("--overwrite", is_flag=True,
              help="Also replace media the games already have (with --put-in, or later with put-in --overwrite). The old files are kept, and undo puts them back.")
@click.option("--put-in", "put_in_after", is_flag=True,
              help="Put the batch into HyperSpin's media when it is made, as put-in --apply: only empty "
                   "places (or stand-ins), and generate-media undo takes it out.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Launch the games and record them. Without it, only list them.")
def generate_media_record(systems, games, count, seconds, wait, settle, minutes, screenshots, skip_stills, no_sound,
                          crop, presses, play, keys_file, show_hidden, cleanup_mode, resume, stage_dir, verbose, yes,
                          overwrite, put_in_after, apply_changes, stop_after_failures, no_copy, size):
    """Launch games and record the videos (or stills) a wheel is missing.

    Takes over the screen. Each game is launched through RocketLauncher, runs
    --wait seconds, is recorded once its picture moves (a still once it isn't
    black or nearly black), and is closed. A black, nearly black or frozen
    picture, or another window in front, is never saved as the video. Play
    statistics are put back after every game.

    A later disk, side or tape of a game ("(Disk 2)", "(Side B)") shows
    little when launched alone, so when the game's first part has a video
    or still, that is copied to it instead (--no-copy launches it).

    Won't start while HyperSpin or a game is open, or until nobody has used
    the PC for 15 seconds. Any key, control-panel button or mouse click stops
    it, and so do 5 games in a row that didn't start (--stop-after-failures).
    Windows only, with ffmpeg.

    \b
    Examples:
      spindoctor generate-media record -s "Sega Naomi" --count 10
      spindoctor generate-media record -s "Sega Naomi" --count 10 --apply
      spindoctor generate-media record -s MAME -g pacman --press 25:5 --press 27:1 --apply
      spindoctor generate-media record -s "Handheld Games" --wait 5 --settle 3 --press 2:Enter --play "Up Down A B" --apply
      spindoctor generate-media record -s "Handheld Games" --play "Up Down A" --keys-file handheld-keys.txt --apply
      spindoctor generate-media record -s "Nintendo DS" --press 25:Click@50%,75% --press 30:A --play "A B Click@50%,70%" --apply
      spindoctor generate-media record -s "PC Games" --size 1280x720 --apply
      spindoctor generate-media record --resume --apply
    """
    from . import _testrun, clips, gamecapture, gametest, genmedia
    from .playtime import format_duration

    config = _gen_config()
    if not config.rocketlauncher_dir:
        err_console.print("[red]Set rocketlauncher_dir first[/red] ([cyan]spindoctor config set[/cyan]).")
        sys.exit(1)
    run_dir = stage = None
    try:
        if resume:
            found = gamecapture.unfinished_run(config)
            if found is None:
                console.print("There's no unfinished recording to carry on.")
                return
            run_dir, info = found
            capture = gamecapture.resumed_settings(info)
            stage = genmedia.Stage.load(Path(info["stage"]))
            wheels = {r.get("System", "") for r in gametest.read_csv(run_dir / "plan.csv")}
            plan = gamecapture.resumed_plan(config, run_dir,
                                            [genmedia.wheel_state(config, w) for w in sorted(wheels)])
            done = {(r["System"], r["Game"]) for r in gametest.read_csv(run_dir / "results.csv")}
            left = sum(1 for g in plan.plan.to_launch if (g.system, g.game) not in done)
            console.print(f"Carrying on the recording of {escape(gamecapture.describe_run(run_dir, info))}: "
                          f"{left} game(s) left.  [dim]{escape(str(run_dir))}[/dim]")
            if plan.got_video:
                got = plan.got_video
                console.print(f"{len(got)} game(s) got a {'video' if capture.video else 'video or still'} since, "
                              "so they are left out: "
                              + escape(", ".join(g.title or g.name for g in got[:10]))
                              + (f", and {len(got) - 10} more" if len(got) > 10 else "") + ".")
        else:
            capture = gamecapture.CaptureSettings(
                wait=wait, settle=settle, seconds=seconds, minutes=minutes, video=not screenshots, sound=not no_sound,
                crop=crop, size=size or clips.CLIP_SIZE, presses=gamecapture.parse_presses(presses),
                play=gamecapture.parse_play(play),
                own_keys=gamecapture.parse_keys_file(keys_file) if keys_file else [],
                stop_after_failures=stop_after_failures)
            if not systems:
                raise genmedia.GenMediaError("Name the wheel to record with --system.")
            states = _gen_states(config, systems, False)
            _gen_unmatched(states, games)
            plan = gamecapture.plan_capture(config, states, patterns=games,
                                            count=count, video=not screenshots, show_hidden=show_hidden,
                                            overwrite=overwrite, copy_parts=not no_copy, skip_stills=skip_stills)
            left = plan.games
    except (gamecapture.CaptureError, genmedia.GenMediaError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    for wheel, why in plan.problems:
        console.print(f"[yellow]{escape(wheel)}:[/yellow] {escape(why)}")
    unready = [g for g in plan.plan.games if not g.launch]
    if not resume:
        console.print(f"{left} game(s) to record"
                      + (f", {len(unready)} can't be launched" if unready else "") + ".")
        stills = plan.stills
        if stills:
            console.print(f"{stills} of them only {'has' if stills == 1 else 'have'} a still; "
                          "--skip-stills leaves those out.")
        if plan.left_stills:
            n = plan.left_stills
            console.print(f"[dim]{n} game{'' if n == 1 else 's'} that only {'has' if n == 1 else 'have'} "
                          f"a still {'is' if n == 1 else 'are'} left out (--skip-stills).[/dim]")
        for g in plan.plan.games if verbose or len(plan.plan.games) <= 20 else ():
            why = f"  [red]{escape(g.reason)}[/red]" if g.reason else _gen_bad_video(plan.states.get((g.system, g.game)))
            console.print(f"  {escape(g.system)} > {escape(g.description or g.game)}{why}")
        bad = sum(1 for s in plan.states.values() if s.video == "broken")
        if bad:
            console.print(f"{bad} of them {'has' if bad == 1 else 'have'} a file where the video goes that holds "
                          "no video or picture, so HyperSpin shows nothing; put-in replaces it (kept for undo).")
        if plan.not_games:
            from .not_games import not_a_game

            n = len(plan.not_games)
            console.print("1 wheel entry isn't a game, so it is never launched." if n == 1 else
                          f"{n} wheel entries aren't games, so they are never launched.")
            for wheel, title, why in plan.not_games if verbose or n <= 20 else ():
                console.print(f"  {escape(wheel)} > {escape(title)}  [yellow]{escape(not_a_game(why))}[/yellow]")
        if plan.left_hidden:
            console.print(f"[dim]{plan.left_hidden} game(s) are hidden from their wheel and left out "
                          "(--show-hidden records them too).[/dim]")
        _gen_print_copies(plan, verbose)
        if keys_file:
            own = sum(1 for g in plan.plan.to_launch if capture.own_keys_for(g.game, g.description) is not None)
            console.print(f"{own} of them get their own keys from {escape(Path(keys_file).name)} "
                          f"({len(capture.own_keys)} line(s)); the rest get this run's.")
    if not left:
        if plan.copies and not apply_changes:
            _print_dry_run(False, "Nothing was copied.")
        elif plan.copies:
            # Copies only: nothing is launched, so none of the checks below are needed.
            stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""), "copied videos")
            errors = _gen_copy_parts(stage, plan.copies)
            stage.finish()
            _gen_staged(stage, errors, config=config, put_in=put_in_after, overwrite=overwrite)
        elif resume and apply_changes:
            gamecapture.close_run(run_dir)
            console.print("Nothing is left to record, so this recording counts as finished.")
        return
    need = format_duration(capture.estimate(left))
    limit = (f" It stops after {capture.minutes} minutes; --resume carries on."
             if capture.minutes and left * capture.per_game() > capture.minutes * 60 else "")
    console.print(f"That takes over the screen for about {need}.{limit}")
    if tuple(capture.size) != clips.CLIP_SIZE:
        console.print("[dim]Each {} fits inside {}x{}, keeping the game's shape (--size).[/dim]".format(
            "video and still" if capture.video else "still", *capture.size))
    if not capture.video and capture.settle:
        console.print(f"[dim]A game whose picture is still black or nearly black after --wait gets up to "
                      f"{capture.settle} s more (--settle).[/dim]")
    if not apply_changes:
        _print_dry_run(False, "Nothing was launched.")
        return
    if sys.platform != "win32":
        err_console.print("[red]Recording needs Windows: RocketLauncher only runs there.[/red]")
        sys.exit(1)
    try:
        tools = clips.find_tools(config)
        platform = gametest.WindowsPlatform()
        report = gametest.recover(config, platform)
        if report is not None:
            _print_test_recovery(report)
        gamecapture.check_ready(config, platform)
        if not yes and not click.confirm(f"Start recording {left} game(s) now?", default=False):
            console.print("Nothing was started.")
            return
        gamecapture.wait_until_idle(platform, lambda text: console.print(f"[dim]{escape(text)}[/dim]"))
        gamecapture.check_ready(config, platform)
    except (gamecapture.CaptureError, clips.ClipError, _testrun.ActiveRunError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    if stage is None:
        stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""),
                                      "screenshots" if screenshots else "recordings")
    for line in _gen_copy_parts(stage, plan.copies) if plan.copies else ():
        err_console.print(f"[red]{escape(line)}[/red]")
    console.print("Leave the PC alone now. Any key, button or mouse click stops it, and so does Ctrl+C here.")

    from ._loopback import LoopbackRecorder

    def show(number, total, item, result, left_s):
        style = _TEST_STYLE.get(result.status, "")
        console.print(f"[{number:>4}/{total}] {escape(item.system)} > {escape(item.description or item.game)}  "
                      f"[{style}]{escape(result.reason)}[/{style}]  "
                      f"[dim]({result.seconds}s, {format_duration(int(left_s))} left)[/dim]")

    try:
        done = gamecapture.record(config, plan, capture, stage, platform, tools, run_dir=run_dir,
                                  sound_factory=LoopbackRecorder, on_result=show, cleanup=cleanup_mode)
    except KeyboardInterrupt:
        err_console.print("\n[yellow]Stopped.[/yellow] The play statistics are back; "
                          "[cyan]spindoctor generate-media record --resume --apply[/cyan] carries on.")
        sys.exit(130)
    c = done.run.counts
    console.print(f"\n{c.get('PASS', 0)} recorded, {c.get('WARN', 0)} still only, {c.get('FAIL', 0)} with nothing saved.")
    if not done.run.finished:
        console.print(f"Stopped early: {escape(done.halted or 'not every game was recorded')}. "
                      "[cyan]spindoctor generate-media record --resume --apply[/cyan] carries on.")
        if not stage.items:
            # --resume carries on in this batch, so an empty one stays.
            console.print("Nothing was made yet.")
            return
    _gen_staged(stage, [], config=config, put_in=put_in_after, overwrite=overwrite)


@generate_media_group.command("placeholders")
@_gen_wheel_options
@click.option("--no-video-clip", "frontend", is_flag=True,
              help="Make a new clip for HyperSpin's own No Video.flv instead: one file that plays for "
                   "every game on every wheel without a video. No wheel needed.")
@click.option("--kind", type=click.Choice(["clip", "picture"]), default="clip", show_default=True,
              help="clip: a video saying \"No video found\". picture: a still saying \"No screenshot found\".")
@click.option("--background", type=click.Choice(["blue", "snow"]), default="blue", show_default=True)
@click.option("--text", default="", help="Say something else.")
@click.option("--show-hidden", is_flag=True, help="Also games the wheel hides for having no picture.")
@click.option("--redo", is_flag=True, help="Make placeholders again that are there already.")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--verbose", "-v", is_flag=True, help="List every game.")
@click.option("--put-in", "put_in_after", is_flag=True,
              help="Put the batch into HyperSpin's media when it is made, as put-in --apply: only empty "
                   "places (or stand-ins), and generate-media undo takes it out.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Make them, in a staging folder. Without it, only list them.")
def generate_media_placeholders(systems, all_systems, games, frontend, kind, background, text, show_hidden,
                                redo, stage_dir, verbose, put_in_after, apply_changes):
    """Make "No video found" placeholders for games with no video and no still.

    They carry the game's title and are marked: reports still count those
    games as missing their video, a download or import replaces them, and
    `generate-media remove` takes them out.
    """
    from . import clips, genmedia, titleart

    config = _gen_config()
    picked = []
    if not frontend:
        states = _gen_states(config, systems, all_systems)
        _gen_unmatched(states, games)
        for s in states:
            for why in filter(None, (s.problem, s.video_problem)):
                console.print(f"[yellow]{escape(s.system)}:[/yellow] {escape(why)}")
            picked += genmedia.plan_placeholders(s, games=games, show_hidden=show_hidden, redo=redo)
        console.print(f"{len(picked)} game(s) have neither a video nor a still picture.")
        for g in picked if verbose or (len(picked) <= 20 and not apply_changes) else ():
            console.print(f"  {escape(g.system)} > {escape(g.title)}")
        if not picked:
            return
    else:
        console.print("A new clip for HyperSpin's own No Video.flv, which plays for every game without a video.")
    if not apply_changes:
        _print_dry_run(False, "No placeholders were made.")
        return
    try:
        tools = clips.find_tools(config) if frontend or kind == "clip" else None
        stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""),
                                      "No Video clip" if frontend else "placeholders")
        errors: list = []
        if frontend:
            genmedia.make_frontend_clip(stage, background=background, text=text, tools=tools)
        else:
            with _make_progress(count=True) as prog:
                task = prog.add_task("Making placeholders…", total=len(picked))
                errors = genmedia.make_placeholders(
                    stage, picked, kind=kind, background=background, text=text, tools=tools,
                    progress=lambda n, _total, title: prog.update(task, completed=n, description=escape(title[:40])))
    except (clips.ClipError, titleart.TitleArtError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    stage.finish()
    _gen_staged(stage, errors, config=config, put_in=put_in_after)


@generate_media_group.command("fonts")
@click.option("--find", default="", help="Only fonts whose name has this in it.")
def generate_media_fonts(find):
    """List the fonts installed on this PC, by the name --font takes.

    wheel-pictures --font accepts any of these names (or a font file).
    """
    from . import titleart

    try:
        fonts = titleart.installed_fonts()
    except titleart.TitleArtError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    shown = {name: path for name, path in fonts.items() if find.lower() in name.lower()}
    for name, path in shown.items():
        console.print(f"{escape(name)}  [dim]{escape(str(path))}[/dim]", highlight=False)
    console.print(f"[dim]{len(shown)} of {len(fonts)} font(s).[/dim]")


@generate_media_group.command("menu-video")
@click.option("--system", "-s", "systems", multiple=True, help=_GEN_WHEELS_HELP)
@click.option("--all", "all_systems", is_flag=True, help="Every wheel on the Main Menu that has no video there.")
@click.option("--game", "-g", "games", multiple=True,
              help="The games whose clips to use, in this order (name or title, * and ? wildcards). "
                   "Default: --count of them, spread over the wheel.")
@click.option("--count", type=click.IntRange(2, 30), default=8, show_default=True, help="How many clips.")
@click.option("--seconds", type=click.FloatRange(2, 30), default=7.5, show_default=True,
              help="Seconds of each clip.")
@click.option("--from", "start", type=click.FloatRange(0, 600), default=8.0, show_default=True,
              help="Where in each clip its part starts, in seconds: later for recordings that open on menus "
                   "(a clip too short for that gives its last part).")
@click.option("--size", callback=_parse_video_size, default=None, metavar="WIDTHxHEIGHT",
              help="Video size [default: 640x480]. Each clip keeps its shape inside it (black bars). "
                   "1280x720 for a Main Menu theme whose video fills the 16:9 screen, like the blank one "
                   "theme-fill installs: it stretches a 640x480 video a third wider.")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--overwrite", is_flag=True,
              help="Also replace media the games already have (with --put-in, or later with put-in --overwrite). The old files are kept, and undo puts them back.")
@click.option("--put-in", "put_in_after", is_flag=True,
              help="Put the batch into HyperSpin's media when it is made, as put-in --apply: only empty "
                   "places (or stand-ins), and generate-media undo takes it out.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Make them, in a staging folder. Without it, only list the clips.")
def generate_media_menu_video(systems, all_systems, games, count, seconds, start, size, stage_dir, overwrite,
                              put_in_after, apply_changes):
    """Make a wheel's Main Menu video from its own game videos.

    HyperSpin plays Media\\Main Menu\\Video\\<wheel>.mp4 while that wheel is
    picked on the Main Menu. This joins a few seconds of each of the wheel's
    own videos (8 by default, spread over the wheel; not stills, placeholders
    or parents' videos) with short fades, at 640x480 (--size) with their
    sound. Put the wheel's recordings in first. A wheel that has a Main Menu
    video is left alone.
    """
    from . import clips, genmedia

    size = size or clips.CLIP_SIZE
    config = _gen_config()
    states = _gen_states(config, systems, all_systems)
    _gen_unmatched(states, games)
    menu = genmedia.wheel_state(config, genmedia.MAIN_MENU)
    jobs = [genmedia.plan_menu_video(menu, s, games=games, count=count, overwrite=overwrite) for s in states]
    ready = [j for j in jobs if j.clips]
    for job in jobs:
        if len(job.clips) == 1:
            console.print(f"  {escape(job.system)}: 1 clip ({escape(job.titles[0])}), "
                          f"{seconds * genmedia.ONE_CLIP_PARTS:g} s of it")
        elif job.clips:
            console.print(f"  {escape(job.system)}: {len(job.clips)} clips ({escape(', '.join(job.titles))})")
        elif not all_systems or "has a video" not in job.why:
            console.print(f"  [yellow]{escape(job.system)}:[/yellow] not made: {escape(job.why)}")
    console.print(f"{len(ready)} Main Menu video(s) to make, {seconds:g} s of each clip from {start:g} s in, "
                  f"{size[0]}x{size[1]}.")
    if not ready:
        return
    if not apply_changes:
        _print_dry_run(False, "No videos were made.")
        return
    try:
        tools = clips.find_tools(config)
        stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""), "menu videos")
    except (clips.ClipError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    errors: list = []
    for job in ready:
        try:
            genmedia.make_menu_video(stage, job, tools=tools, seconds=seconds, start=start, size=size)
        except (clips.ClipError, OSError) as exc:
            errors.append(f"{job.system}: {exc}")
    stage.finish()
    _gen_staged(stage, errors, config=config, put_in=put_in_after, overwrite=overwrite)


@generate_media_group.command("launch-screens")
@_gen_wheel_options
@click.option("--picture", type=click.Path(exists=True), default=None,
              help="Your own background: a picture for every screen, or a folder of pictures named like the "
                   "games (and the wheel, for its own screen). Default: each game's own picture.")
@click.option("--frame", "frame_at", type=click.FloatRange(0, 3600), default=None, metavar="SECONDS",
              help="For a background from a game's video, its frame this many seconds in. "
                   "Default: the liveliest of four frames.")
@click.option("--art", "art", multiple=True, type=click.Choice(["Artwork1", "Artwork2", "Artwork3", "Artwork4", "none"]),
              help="The theme art slots whose pictures go bottom left, in order (repeatable). "
                   "[default: Artwork3 Artwork4, the box and cartridge] none: no art.")
@click.option("--no-logo", is_flag=True, help="Leave out the game's wheel picture at the top.")
@click.option("--wheel-screen/--no-wheel-screen", default=True, show_default=True,
              help="Also the wheel's own screen (Fade\\<wheel>\\_Default), for games without theirs, "
                   "when it has none. Not with --game.")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--verbose", "-v", is_flag=True, help="List every screen.")
@click.option("--overwrite", is_flag=True,
              help="Also make screens for games that have one, and with --put-in (or later put-in --overwrite) "
                   "replace their layers of the same name. The old files are kept, and undo puts them back.")
@click.option("--put-in", "put_in_after", is_flag=True,
              help="Put the batch into RocketLauncher's media when it is made, as put-in --apply: only games "
                   "without a launch screen, and generate-media undo takes it out.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Make them, in a staging folder. Without it, only list them.")
def generate_media_launch_screens(systems, all_systems, games, picture, frame_at, art, no_logo, wheel_screen,
                                  stage_dir, verbose, overwrite, put_in_after, apply_changes):
    """Make RocketLauncher launch screens from each game's own media.

    While a game starts, RocketLauncher shows its fade screen, from the
    pictures in Media\\Fade\\<wheel>\\<game>. This makes a game's two: its
    Layer 1, the whole screen, a picture of the game blurred and darkened;
    and its Layer 2 over it, see-through, with the game's wheel picture at
    the top and its box and cartridge (Artwork3 and Artwork4) bottom left,
    clear of RocketLauncher's loading bar in the middle. Layer 2 is named
    the way the wheel's Fade_Layer_2_Prefix says.

    \b
    The picture: --picture, else the game's own Images\\Backgrounds picture,
    else its still in Video, else a frame of its video (needs ffmpeg), else a
    plain background. Games with a launch screen are left alone, and so are
    clones without one, which show their parent's.
    """
    from . import clips, genmedia, launchscreen, titleart

    config = _gen_config()
    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    if rl_dir is None or not rl_dir.is_dir():
        err_console.print("[red]Set rocketlauncher_dir first[/red] ([cyan]spindoctor config set "
                          "rocketlauncher_dir ...[/cyan]): launch screens go in RocketLauncher's media.")
        sys.exit(1)
    try:
        pictures = launchscreen.Pictures.from_option(picture)
    except launchscreen.LaunchScreenError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    slots = () if "none" in art else tuple(art or launchscreen.DEFAULT_ART)
    states = _gen_states(config, systems, all_systems)
    _gen_unmatched(states, games)
    settings: dict = {}
    jobs: list = []
    for state in states:
        if state.problem:
            console.print(f"[yellow]{escape(state.system)}:[/yellow] {escape(state.problem)}")
            continue
        fade = settings[state.system] = launchscreen.fade_settings(rl_dir, state.system)
        plan = genmedia.plan_launch_screens(state, fade, games=games, overwrite=overwrite,
                                            wheel_screen=wheel_screen, pictures=pictures, art=slots,
                                            logo=not no_logo)
        jobs += plan.jobs
        kinds: dict = {}
        for job in plan.jobs:
            if job.game is not None:
                kinds[job.source.kind] = kinds.get(job.source.kind, 0) + 1
        made = sum(kinds.values())
        said = ", ".join(f"{n} {what}" for what, n in (
            ("from your picture", kinds.get("yours", 0)), ("from a background picture", kinds.get("background", 0)),
            ("from a still", kinds.get("still", 0)), ("from a video frame", kinds.get("video", 0)),
            ("plain", kinds.get("", 0))) if n)
        line = f"  {escape(state.system)}: {made} game(s)" + (f" ({said})" if said else "")
        if plan.have:
            line += f"; {plan.have} have their own"
        if plan.from_parent:
            line += f"; {plan.from_parent} clone(s) show their parent's"
        if any(j.game is None for j in plan.jobs):
            line += "; and the wheel's own screen"
        elif plan.wheel_has:
            line += "; the wheel has its own screen"
        console.print(line)
        console.print(f"    [dim]{escape(str(fade.fade_dir / state.system))}, Layer 2 named "
                      f"\"{escape(fade.layer2)}\" (Fade_Layer_2_Prefix), {fade.size[0]}x{fade.size[1]}[/dim]")
        for job in plan.jobs if verbose or (len(plan.jobs) <= 20 and not apply_changes) else ():
            art_said = ", ".join(p.parent.name for p in job.art)
            console.print(f"    {escape(job.title)}  [dim]{escape(job.source.note)}"
                          + (f"; {escape(art_said)}" if art_said else "") + "[/dim]")
    console.print(f"{len(jobs)} launch screen(s) to make.")
    if not jobs:
        return
    if not apply_changes:
        _print_dry_run(False, "No launch screens were made.")
        return
    tools = None
    if any(j.source.kind == "video" for j in jobs):
        try:
            tools = clips.find_tools(config)
        except clips.ClipError as exc:
            err_console.print(f"[yellow]{escape(str(exc))}[/yellow] Screens from a video are left out: "
                              "give them a picture with --picture.")
    try:
        titleart._need_pillow()
        stage = genmedia.Stage.create(genmedia.stage_root(config, stage_dir or ""), "launch screens")
    except (titleart.TitleArtError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    with _make_progress(count=True) as prog:
        task = prog.add_task("Making launch screens…", total=len(jobs))
        errors = genmedia.make_launch_screens(
            stage, jobs, settings, tools=tools, frame_at=frame_at,
            progress=lambda n, _total, title: prog.update(task, completed=n, description=escape(title[:40])))
    stage.finish()
    _gen_staged(stage, errors, config=config, put_in=put_in_after, overwrite=overwrite)


@generate_media_group.command("remove")
@_gen_wheel_options
@click.option("--kind", "kinds", multiple=True, type=click.Choice(["clip", "picture", "drawn"]),
              help="Which stand-ins: placeholder clips, placeholder pictures, drawn wheel titles. "
                   "Repeatable (default: clip and picture).")
@click.option("--apply", "apply_changes", is_flag=True, help="Delete them. Without it, only count them.")
def generate_media_remove(systems, all_systems, games, kinds, apply_changes):
    """Take placeholders (and drawn titles) out of HyperSpin's media again.

    Deletes only files SpinDoctor made and that haven't changed since.
    """
    from . import genmedia, placeholders

    config = _gen_config()
    kinds = kinds or ("clip", "picture")
    try:
        wheels = genmedia.resolve_wheels(config, systems, all_systems)
    except genmedia.GenMediaError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    removed = 0
    states = {w: genmedia.wheel_state(config, w) for w in wheels} if games else {}
    _gen_unmatched(states.values(), games)
    for system, folder in genmedia.standin_folders(config, wheels):
        found = placeholders.find(folder, kinds)
        names = None
        if games:
            wanted = {g.name for g in genmedia.matching(states[system].games, games)}
            found = [(p, e) for p, e in found if e.game in wanted]
            names = wanted
        if not found:
            continue
        if not apply_changes:
            removed += len(found)
            console.print(f"{escape(system)}: {len(found)} in {escape(str(folder))}")
            continue
        result = placeholders.remove(folder, kinds, names)
        removed += len(result.removed)
        console.print(f"{escape(system)}: {len(result.removed)} removed from {escape(str(folder))}")
        for path in result.changed:
            console.print(f"  [yellow]left alone (changed since):[/yellow] {escape(str(path))}")
        for line in result.errors:
            err_console.print(f"  [red]{escape(line)}[/red]")
            _mark_failed()
    if not removed:
        console.print("No placeholders to remove.")
    elif not apply_changes:
        _print_dry_run(False, f"{removed} file(s) would be deleted.")


@generate_media_group.command("tidy")
@_gen_wheel_options
@click.option("--apply", "apply_changes", is_flag=True,
              help="Take them out of the lists. Without it, only list them.")
def generate_media_tidy(systems, all_systems, games, apply_changes):
    """Take files that real media replaced out of the placeholder lists.

    An entry in a spindoctor-placeholders*.json goes when its file is gone or
    isn't the one SpinDoctor made any more (another size or checksum): real
    media copied in by hand, or by an older SpinDoctor. No media file is touched.
    """
    from . import genmedia, placeholders

    config = _gen_config()
    try:
        wheels = genmedia.resolve_wheels(config, systems, all_systems)
    except genmedia.GenMediaError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    total = 0
    states = {w: genmedia.wheel_state(config, w) for w in wheels} if games else {}
    _gen_unmatched(states.values(), games)
    for system, folder in genmedia.standin_folders(config, wheels):
        names = None
        if games:
            names = {g.name for g in genmedia.matching(states[system].games, games)}
        try:
            found = placeholders.tidy(folder, names) if apply_changes else placeholders.stale(folder, names)
        except OSError as exc:
            err_console.print(f"[red]{escape(system)}: {escape(str(exc))}[/red]")
            _mark_failed()
            continue
        if not found:
            continue
        total += len(found)
        done = "taken out of the list" if apply_changes else "no longer placeholders"
        console.print(f"{escape(system)}: {len(found)} {done} in {escape(str(folder))}")
        for entry in found:
            console.print(f"  [dim]{escape(entry.name)}[/dim]")
    if not total:
        console.print("No list entries to tidy.")
    elif not apply_changes:
        _print_dry_run(False, f"{total} list entr{'y' if total == 1 else 'ies'} would be taken out.")


@generate_media_group.command("stages")
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
def generate_media_stages(stage_dir):
    """List the staged batches, newest first."""
    from . import genmedia

    root = genmedia.stage_root(_cfg(), stage_dir or "")
    stages = genmedia.list_stages(root)
    if not stages:
        console.print(f"No staged batches in {escape(str(root))}.")
        return
    table = Table(box=box.SIMPLE)
    for col in ("Batch", "Files", "State"):
        table.add_column(col)
    for s in stages:
        table.add_row(escape(s.name), str(len(s.items)),
                      f"put in {escape(s.put_in_at.replace('T', ' '))}" if s.put_in_at
                      else "empty" if not s.items
                      else "waiting" if len(s.waiting_items) == len(s.items)
                      else f"{len(s.waiting_items)} waiting")
    console.print(table)
    console.print(f"[dim]{escape(str(root))}[/dim]")


@generate_media_group.command("put-in")
@click.argument("batch", required=False, default="")
@click.option("--system", "-s", "systems", multiple=True, help="Only this wheel's files. Repeatable.")
@click.option("--game", "-g", "games", multiple=True, help=_GEN_GAMES_HELP)
@click.option("--stage-dir", type=click.Path(file_okay=False), default=None, help=_GEN_STAGE_HELP)
@click.option("--all", "all_batches", is_flag=True,
              help="Every waiting batch at once. Each place gets the best file of them all: real media "
                   "over a stand-in, a video over a still, then the newest. What was left out before because its "
                   "place was filled replaces nothing, even with --overwrite: name its batch for that.")
@click.option("--overwrite", is_flag=True,
              help="Also replace media the games already have (not with placeholders). The old files are kept, "
                   "and undo puts them back.")
@click.option("--verbose", "-v", is_flag=True, help="List every file.")
@click.option("--apply", "apply_changes", is_flag=True, help="Copy the files. Without it, only list them.")
def generate_media_put_in(batch, systems, games, stage_dir, all_batches, overwrite, verbose, apply_changes):
    """Copy a staged batch into HyperSpin's media (default: the newest with something to put in).

    Fills only places that are still empty or hold a placeholder; a drawn
    title or placeholder replaces only an older one. Files deleted from the
    staging folder are left out. `generate-media undo` takes the batch out
    again; after --all, it takes all of them out.
    """
    from . import genmedia

    config = _gen_config()
    if all_batches:
        if batch:
            err_console.print("[red]Give a batch or --all, not both.[/red]")
            sys.exit(2)
        _gen_put_in_all(config, systems, games, stage_dir, verbose, apply_changes, overwrite)
        return
    root = genmedia.stage_root(config, stage_dir or "")
    try:
        if batch:
            stage = genmedia.find_stage(root, batch)
            # A batch partly in gives what still waits; a named wheel or game,
            # or a batch that is in, goes in again when asked for.
            waiting = bool(stage.waiting_items) and not games and not systems
            plan = genmedia.plan_put_in(config, stage, systems=systems, games=games, overwrite=overwrite,
                                        waiting=waiting)
        else:
            stage, plan = genmedia.next_put_in(config, root, systems=systems, games=games, overwrite=overwrite)
    except genmedia.GenMediaError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    for name in genmedia.unmatched(((i.game, i.title) for i in stage.items), games):
        err_console.print(f"[yellow]No file for \"{escape(name)}\" in this batch.[/yellow] Check the name.")
    going = [p for p in plan if p.action != "skip"]
    skipped = [p for p in plan if p.action == "skip"]
    console.print(f"{escape(stage.name)}: {len(going)} file(s) to put in, {len(skipped)} left out.")
    listed = verbose or (len(going) <= 20 and not apply_changes)
    for p in going if listed else ():
        note = f" [dim]({escape(p.why)})[/dim]" if p.why else (" [dim](replaces a placeholder)[/dim]"
                                                              if p.action == "replace" else "")
        console.print(f"  {escape(p.item.system)} > {escape(p.item.title)}  →  {escape(str(p.target))}{note}")
    _gen_print_left_out(skipped, verbose)
    if not going and not apply_changes:
        return
    _gen_print_replaced(going)
    if not apply_changes:
        _gen_print_stills(going, names=not listed)
        _print_dry_run(False, "Nothing was copied.")
        return
    try:
        result = genmedia.put_in(config, stage, plan, overwrite=overwrite)
    except (genmedia.GenMediaError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    console.print(f"[green]{len(result.imported)} file(s) put in.[/green]")
    for path, why in result.skipped:
        console.print(f"  [yellow]left out:[/yellow] {escape(path.name)}: {escape(why)}")
        _mark_failed()
    _gen_print_stills(going, result, names=not verbose)
    _print_import_videos(result)
    _print_record_error(result)
    if result.manifest_path:
        console.print("[cyan]spindoctor generate-media undo --apply[/cyan] takes them out again.")
    if result.imported and stage.waiting_items:
        console.print(f"{len(stage.waiting_items)} file(s) of this batch are still waiting to be put in.")


def _gen_put_in_all(config, systems, games, stage_dir, verbose, apply_changes, overwrite=False) -> None:
    """``put-in --all``: every waiting batch, each place given the best file."""
    from . import genmedia

    root = genmedia.stage_root(config, stage_dir or "")
    stages = genmedia.waiting_stages(root)
    if not stages:
        console.print(f"Nothing is waiting to be put in ({escape(str(root))}).")
        return
    try:
        plans = genmedia.plan_put_in_all(config, stages, systems=systems, games=games, overwrite=overwrite)
    except genmedia.GenMediaError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    for name in genmedia.unmatched(((i.game, i.title) for s in stages for i in s.waiting_items), games):
        err_console.print(f"[yellow]No file for \"{escape(name)}\" is waiting.[/yellow] Check the name.")
    total = 0
    for stage, plan in plans:
        going = [p for p in plan if p.action != "skip"]
        better = [p for p in plan if p.better is not None]
        left = [p for p in plan if p.action == "skip" and p.better is None]
        total += len(going)
        console.print(f"{escape(stage.name)}: {len(going)} to put in, {len(better)} with a better file "
                      f"elsewhere, {len(left)} left out.")
        for p in plan if verbose else ():
            what = "→ " + escape(str(p.target)) if p.action != "skip" else f"[dim]left out: {escape(p.why)}[/dim]"
            console.print(f"  {escape(p.item.system)} > {escape(p.item.title)}  {what}")
        if not verbose:
            _gen_print_left_out(left)
    console.print(f"{total} file(s) to put in from {len(plans)} batch(es).")
    if not total and not apply_changes:
        return
    going = [p for _stage, plan in plans for p in plan if p.action != "skip"]
    _gen_print_replaced(going)
    if not apply_changes:
        _gen_print_stills(going, names=not verbose)
        _print_dry_run(False, "Nothing was copied.")
        return
    try:
        result = genmedia.put_in_many(config, plans, source_dir=root, label=f"generate-media: {len(plans)} batches",
                                      overwrite=overwrite)
    except (genmedia.GenMediaError, OSError) as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    console.print(f"[green]{len(result.imported)} file(s) put in.[/green]")
    for path, why in result.skipped:
        console.print(f"  [yellow]left out:[/yellow] {escape(path.name)}: {escape(why)}")
        _mark_failed()
    _gen_print_stills(going, result, names=not verbose)
    _print_import_videos(result)
    _print_record_error(result)
    if result.manifest_path:
        console.print("[cyan]spindoctor generate-media undo --apply[/cyan] takes them all out again.")
    left = sum(len(stage.waiting_items) for stage in stages)
    if result.imported and left:
        console.print(f"{left} file(s) are still waiting to be put in.")


@generate_media_group.command("undo")
@click.option("--system", "-s", "systems", multiple=True,
              help="With --game: the wheel whose games' files go. Repeatable.")
@click.option("--game", "-g", "games", multiple=True,
              help="Take out only these games' files, from whichever put-in brought them (the newest for each "
                   "place), not the whole last put-in: by name or title (* and ? wildcards). Repeatable; "
                   "needs --system.")
@click.option("--apply", "apply_changes", is_flag=True, help="Undo it. Without it, only say what would be undone.")
def generate_media_undo(systems, games, apply_changes):
    """Take the last put-in, or only some games' files, out of HyperSpin's media again.

    Files it replaced come back. The staged files stay, so the batch can be
    put in again. With --system and --game only those games' files go, from
    any put-in still in; the rest of each put-in stays in, and undoing it
    later leaves those games alone. Files already taken out by hand are
    named, and only their record goes.
    """
    from . import genmedia

    if bool(systems) != bool(games):
        err_console.print("[red]Give the wheel (--system) and the games (--game) together, or neither to "
                          "take out the whole last put-in.[/red]")
        sys.exit(2)
    if games:
        _gen_undo_games(systems, games, apply_changes)
        return
    manifest = genmedia.last_put_in()
    if manifest is None:
        console.print("Nothing to undo: no generated media was put in, or what is left of it was changed since.")
        return
    data = json.loads(manifest.read_text(encoding="utf-8"))
    console.print(f"{len(data.get('imports', []))} file(s) put in {escape(str(data.get('timestamp', '')))} "
                  f"from {escape(Path(data.get('source_dir') or '').name)}")
    gone = genmedia.gone_files(data)
    if gone:
        one = len(gone) == 1
        console.print(f"[yellow]{len(gone)} of them {'is' if one else 'are'} no longer there (taken out by "
                      f"hand?): undo only drops {'its' if one else 'their'} record.[/yellow]")
        for dest, replaced in gone:
            note = " [dim](the file it replaced comes back)[/dim]" if replaced else ""
            console.print(f"  [yellow]already gone:[/yellow] {escape(str(dest))}{note}")
    for dest in genmedia.changed_files(data):
        console.print(f"  [yellow]left alone (changed or replaced since):[/yellow] {escape(str(dest))}")
    if not apply_changes:
        _print_dry_run(False, "Nothing was undone.")
        return
    _manifest, summary = genmedia.undo_put_in()
    console.print(f"[green]{summary['reverted']} file(s) undone.[/green]")
    for line in summary.get("notes", []):
        console.print(f"  [yellow]{escape(line)}[/yellow]")
    for line in summary["errors"]:
        err_console.print(f"  [red]{escape(line)}[/red]")
    if summary["errors"]:
        sys.exit(1)


def _gen_undo_games(systems, games, apply_changes) -> None:
    """``undo --system --game``: those games' files, from any put-in."""
    from . import genmedia

    files = genmedia.find_put_in_files(systems, games)
    wheels = " / ".join(systems)
    for pattern in games:
        if not any(f.matches(pattern) for f in files):
            console.print(f"[yellow]No file put in for {escape(pattern)} on {escape(wheels)}.[/yellow]")
    if not files:
        console.print("Nothing to undo for those games.")
        return
    console.print(f"{len(files)} file(s) put in for those games:")
    for f in files:
        comes_back = not f.later and not f.changed
        if f.later:
            what = f"left alone: a later import ({f.later}) put another file there"
        elif not comes_back:
            what = "left alone: it was changed or replaced since"
        elif f.gone:
            what = "already gone (taken out by hand?): only its record goes"
        else:
            what = "taken out"
        if f.backup is not None and comes_back:
            what += ", and the file it replaced comes back"
        if f.also_replaced and comes_back:
            what += f", and {', '.join(p.name for p in f.also_replaced)} comes back"
        source = f" from {f.batch}" if f.batch else ""
        console.print(f"  {escape(f.system)} > {escape(f.title or f.game)}  {escape(str(f.dest))}  "
                      f"[dim](put in {escape(f.when + source)}: {escape(what)})[/dim]")
    if not apply_changes:
        _print_dry_run(False, "Nothing was undone.")
        return
    summary = genmedia.undo_put_in_files(files)
    console.print(f"[green]{summary['reverted']} file(s) undone.[/green]")
    for dest in summary["gone"]:
        console.print(f"  [yellow]already gone:[/yellow] {escape(str(dest))}; its record is dropped")
    for f in summary["left"]:
        console.print(f"  [yellow]left alone:[/yellow] {escape(str(f.dest))}: a later import ({escape(f.later)}) "
                      "put another file there")
    for line in summary.get("notes", []):
        console.print(f"  [yellow]{escape(line)}[/yellow]")
    for line in summary["errors"]:
        err_console.print(f"  [red]{escape(line)}[/red]")
    if summary["errors"]:
        sys.exit(1)
    if summary["reverted"]:
        console.print("The staged files stay in their batches: [cyan]spindoctor generate-media put-in BATCH "
                      "--game GAME --apply[/cyan] puts one back.")


# ─── update-db ────────────────────────────────────────────────────────────────

def _warn_zero_names(system: str, names) -> None:
    """Warn about game names RocketLauncher can't start (update-db, add-system,
    add-pc-system): AutoHotkey reads them as the number 0 ("0x0", "00",
    "0.0"), so RocketLauncher stops with "No romName/dbName was supplied"."""
    from ._ahk import ahk_reads_as_zero, zero_name_suggestion

    for name in sorted({n for n in names if ahk_reads_as_zero(n)}, key=str.casefold):
        console.print(
            f'  [yellow]! "{escape(name)}": RocketLauncher can\'t start a game by this name.[/yellow] '
            'AutoHotkey reads it as the number 0, so RocketLauncher stops with "No romName/dbName '
            f'was supplied". Rename it (file and database name), e.g. to '
            f'"{escape(zero_name_suggestion(name, system))}", and keep "{escape(name.strip())}" '
            "as its description, which the wheel shows."
        )


def _note_commented_out(names) -> None:
    """Say how many games hidden by a commented-out ``<game>`` entry were left
    out (update-db, add-system, add-pc-system): a wheel's own way to keep a
    file off it, so they aren't added back."""
    count = len(set(names))
    if count:
        console.print(f"  [dim]{count} game(s) hidden by a commented-out entry were left out.[/dim]")


def _commented_out_in(config, system: str, names) -> list[str]:
    """The *names* whose ``<game>`` entry in *system*'s database is commented out."""
    try:
        hidden = {n.lower() for n in load_database(system, config.databases_dir).commented_out_names()}
    except (OSError, ValueError):
        return []
    return [n for n in names if n.lower() in hidden]


@cli.command("update-db")
@_system_options
@click.option("--game", "-g", "games", multiple=True,
              help="Only this ROM (file name, no extension; repeat for more). "
                   "Requires --system. Other files without an entry are left out.")
@click.option("--add-missing/--no-add-missing", "add_missing", default=True,
              help="Add stub DB entries for ROMs missing from the database "
                   "(default: on; --no-add-missing to skip). A ROM whose "
                   "<game> entry is commented out (<!-- -->) is hidden on "
                   "purpose and left out.")
@click.option("--remove-orphans", is_flag=True,
              help="Remove entries with no matching ROM. Skipped, with exit "
                   "code 1, for a system whose ROM folder isn't there, such "
                   "as one on a drive that isn't connected.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit XML writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None)
@click.option(
    "--strip-variant-tags/--keep-variant-tags",
    "strip_variants_cli",
    default=None,
    help="Strip region/revision tags from stub display names "
         "(default: keep, e.g. '1942 (Japan)').",
)
def update_db(system, all_systems, games, add_missing, remove_orphans, apply_changes,
              output_dir, strip_variants_cli):
    """Sync Hyperspin XML databases to match ROM directories.

    Adds stub entries for ROMs not in the database; optionally removes entries
    with no matching ROM.  Variant ROM names (region, version, revision) are
    each written as their own individual database entry.

    A ROM whose <game> entry is commented out (<!-- -->), the way older
    builds, HyperList and hand edits hide a game, is left out and counted on
    its own line; remove the comment marks to list it again.

    With --game, only the named ROMs are added (or removed): files kept off
    the wheel on purpose, such as a multi-disc game's Disc 2 or a light-gun
    game listed on another wheel, stay off it.

    Without --game, a disc file an .m3u in its folder plays as part of
    another game ("Game (Disc 2)" in "Game (Disc 1).m3u") is not added; the
    run says how many it left out.
    """
    if games and (not system or all_systems):
        err_console.print("[red]--game requires --system NAME (one system at a time).[/red]")
        sys.exit(1)
    config = _checked_cfg()
    # The Main Menu's entries are wheels, which have no ROM files: every one
    # would look like an orphan.
    from .mainmenu import MAIN_MENU_FOLDER

    if system and not all_systems and system.strip().casefold() == MAIN_MENU_FOLDER.casefold():
        err_console.print(
            "[red]The Main Menu lists wheels, not games, so there are no ROMs to sync it with.[/red]\n"
            "Use [cyan]spindoctor mainmenu[/cyan] to change what it lists."
        )
        sys.exit(1)
    systems = _resolve_systems(config, system, all_systems, own_games=True)
    out_base = Path(output_dir) if output_dir else None
    # casefolded ROM name -> the name as typed, for the --game filter
    wanted = {g.casefold(): g for g in games} if games else None
    unmatched_games = 0

    strip_variants = (
        strip_variants_cli
        if strip_variants_cli is not None
        else config.strip_variant_tags_in_display_name
    )

    _print_dry_run(apply_changes)

    from .audit import RomPathIndex, audit_system, build_stub_entry, missing_rom_folders

    grand_added = grand_removed = grand_in_sync = 0
    not_removed: "list[str]" = []  # systems whose orphans were left alone
    rom_index = RomPathIndex(config)

    for sys_name in systems:
        console.print(f"\n[blue bold]{sys_name}[/blue bold]")
        result = audit_system(sys_name, config, check_media_flag=False, rom_index=rom_index)
        db = load_database(sys_name, config.databases_dir)

        added = removed = 0

        if wanted is not None:
            unmatched_games += _report_update_db_games(
                wanted, result, db, add_missing, remove_orphans)

        if add_missing:
            roms_to_add = [
                e for e in result.roms_only
                if not config.is_ignored(e.rom_name, sys_name)
                and (wanted is None or e.rom_name.casefold() in wanted)
            ]
            if wanted is None and roms_to_add:
                roms_to_add = _leave_out_playlist_discs(roms_to_add, result, apply_changes)
            if roms_to_add:
                console.print(f"  Adding [cyan]{len(roms_to_add)}[/cyan] stub entries…")
                for entry in roms_to_add:
                    stub = build_stub_entry(entry.rom_name, strip_variants=strip_variants,
                                            system_name=sys_name)
                    if not apply_changes:
                        console.print(
                            f"  [yellow]+[/yellow] {escape(entry.rom_name)} "
                            f"→ \"{escape(stub.description)}\""
                        )
                    else:
                        db.upsert_game(stub)
                    added += 1
                _warn_zero_names(sys_name, (e.rom_name for e in roms_to_add))
            if wanted is None:  # with --game, each named one has its own line
                _note_commented_out(e.rom_name for e in result.commented_out_roms)

        if remove_orphans:
            orphans = [
                e for e in result.db_only
                if not config.is_ignored(e.rom_name, sys_name)
                and (wanted is None or e.rom_name.casefold() in wanted)
            ]
            missing = missing_rom_folders(
                sys_name, config, (e.rom_name for e in orphans), rom_index) if orphans else []
            if missing:
                err_console.print(
                    f"  [red]✗[/red] {len(orphans)} entries have no ROM, but none "
                    f"{'were' if apply_changes else 'would be'} removed: this folder isn't there, "
                    f"or can't be read: {escape(', '.join(missing))}"
                )
                not_removed.append(sys_name)
            elif orphans:
                console.print(f"  Removing [cyan]{len(orphans)}[/cyan] orphan entries…")
                for entry in orphans:
                    if not apply_changes:
                        console.print(f"  [red]−[/red] {escape(entry.rom_name)}")
                    else:
                        db.remove_game(entry.rom_name)
                    removed += 1

        console.print(f"  Added: [green]{added}[/green]  Removed: [red]{removed}[/red]")

        if apply_changes and (added or removed):
            saved = _save_system_db(db, config, sys_name, out_base)
            console.print(f"  [green]Saved:[/green] {saved}")
        elif not added and not removed and sys_name not in not_removed:
            console.print("  [green]Database already in sync.[/green]")
            grand_in_sync += 1

        grand_added += added
        grand_removed += removed

    _auto_export_audit(config, systems, auto=apply_changes)

    # ── Trailing grand total ──────────────────────────────────────────────────
    if len(systems) > 1:
        parts = []
        if grand_added:
            parts.append(f"[green]+{grand_added} added[/green]")
        if grand_removed:
            parts.append(f"[red]−{grand_removed} removed[/red]")
        if grand_in_sync:
            parts.append(f"[dim]{grand_in_sync} already in sync[/dim]")
        if parts:
            console.print("\n[bold]Grand total:[/bold] " + "  ".join(parts))

    if unmatched_games:
        err_console.print(
            f"[red]{unmatched_games} --game name(s) matched no ROM file "
            "(file name without its extension).[/red]"
        )
    if not_removed:
        err_console.print(
            f"[red]Entries with no ROM were kept in {len(not_removed)} system(s): "
            f"{escape(', '.join(not_removed))}.[/red]\n"
            "Connect the drive with their games, or correct Rom_Path in RocketLauncher, "
            "then run this again."
        )
    if unmatched_games or not_removed:
        sys.exit(1)


def _leave_out_playlist_discs(roms_to_add, result, apply_changes) -> list:
    """``update-db``: drop later discs an ``.m3u`` beside them already plays as
    part of another game ("Game (Disc 2)" in "Game (Disc 1).m3u"), and say so."""
    from .discs import split_playlist_discs

    keep, skipped = split_playlist_discs(
        roms_to_add, [e.rom_path for e in result.entries if e.rom_path is not None])
    if skipped:
        console.print(
            f"  Left out [cyan]{len(skipped)}[/cyan] disc file(s) an .m3u already plays "
            "as part of another game (name one with --game to add it anyway)."
        )
        if not apply_changes:
            for entry, playlist in skipped:
                console.print(f"  [dim]·[/dim] {escape(entry.rom_name)} [dim]in {escape(playlist.name)}[/dim]")
    return keep


def _report_update_db_games(wanted, result, db, add_missing, remove_orphans) -> int:
    """Say what ``update-db --game`` does with each named ROM.

    Returns how many names matched no ROM file and no entry to remove.
    """
    roms = {e.rom_name.casefold(): e.rom_name for e in result.roms_only}
    orphans = {e.rom_name.casefold(): e.rom_name for e in result.db_only}
    listed = {name.casefold(): name for name in db.games()}
    ignored = {e.rom_name.casefold(): e.rom_name for e in result.entries if e.ignored}
    hidden = {e.rom_name.casefold(): e.rom_name for e in result.commented_out_roms}
    unmatched = 0
    for key, typed in wanted.items():
        if key in ignored:
            console.print(f"  [yellow]![/yellow] {escape(ignored[key])}: on the ignore list, left out")
        elif key in hidden:
            console.print(
                f"  [yellow]![/yellow] {escape(hidden[key])}: hidden by a commented-out entry, "
                "left out (remove the comment marks to list it again)"
            )
        elif key in roms:
            name = roms[key]
            if not add_missing:
                console.print(f"  [yellow]![/yellow] {escape(name)}: no entry, but --no-add-missing")
        elif key in orphans:
            name = orphans[key]
            if not remove_orphans:
                console.print(
                    f"  [yellow]![/yellow] {escape(name)}: listed, but its ROM file is missing "
                    "(--remove-orphans removes the entry)"
                )
        elif key in listed:
            console.print(f"  [dim]=[/dim] {escape(listed[key])}: already listed")
        else:
            err_console.print(f"  [red]✗[/red] {escape(typed)}: no ROM file by that name")
            unmatched += 1
    return unmatched


# ─── generate-config ──────────────────────────────────────────────────────────

def _generate_config_backup(target: Path, config) -> Path:
    """Copy *target* to a timestamped ``.bak`` and return the backup path.

    With ``backup_dir`` set, the backup goes under
    ``backup_dir/RocketLauncher/`` at the same relative path the file has
    under ``rocketlauncher_dir`` (``Settings/<System>/Emulators.ini.<stamp>.bak``).
    Every folder-layout system's file is called ``Emulators.ini``, so a single
    flat folder made backups written in the same second overwrite each other.
    Files outside ``rocketlauncher_dir`` (Main Menu.xml) keep their parent
    folder's name.  Without ``backup_dir`` the backup is a
    ``<stem>.<stamp>.bak`` sidecar next to the file.  An existing backup is
    never overwritten.
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    _bak_root = Path(config.backup_dir) if getattr(config, "backup_dir", "") else None
    if _bak_root:
        rel_parent = Path(target.parent.name)
        if config.rocketlauncher_dir:
            try:
                rel_parent = target.parent.relative_to(Path(config.rocketlauncher_dir))
            except ValueError:
                pass
        dest_dir = _bak_root / "RocketLauncher" / rel_parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        bak = unique_path(dest_dir / f"{target.name}.{stamp}.bak")
    else:
        bak = unique_path(target.with_suffix(f".{stamp}.bak"))
    shutil.copy2(target, bak)
    return bak


@cli.command("generate-config")
@click.option("--all", "all_systems", is_flag=True, default=False,
              help="Generate config for all detected systems.")
@_single_system_option("--system", "-s", default=None, help="Target a single system.")
@click.option("--rl/--no-rl", "gen_rl", default=True,
              help="Generate RocketLauncher system INI files (default: on).")
@click.option("--main-menu/--no-main-menu", "gen_menu", default=True,
              help="Generate HyperSpin Main Menu.xml (default: on).")
@click.option("--db-stubs/--no-db-stubs", "gen_stubs", default=False,
              help="Create empty database XMLs for systems without one.")
@click.option("--global-emulators/--no-global-emulators", "gen_global", default=True,
              help="Write Settings/Global Emulators.ini if missing (default: on).")
@click.option("--overwrite-global", is_flag=True,
              help="Overwrite an existing Global Emulators.ini "
                   "(default: leave user customizations alone).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write all output here instead of in-place.")
def generate_config(all_systems, system, gen_rl, gen_menu, gen_stubs,
                    gen_global, overwrite_global, apply_changes, output_dir):
    """Generate RocketLauncher INI files and the HyperSpin Main Menu database.

    \b
    What gets generated:
      - RocketLauncher Settings/<SystemName>.ini  (one per system)
      - Databases/Main Menu/Main Menu.xml         (lists all systems; with
                                                   --system, only adds that one)
      - Databases/<SystemName>/<SystemName>.xml   (stubs, with --db-stubs)

    \b
    Examples:
      # Dry run — see what would be created (default)
      spindoctor generate-config

      # Write into a staging folder, review, then copy
      spindoctor generate-config --output-dir D:\\Output --apply

      # Write in-place (requires rocketlauncher_dir to be configured)
      spindoctor generate-config --apply
    """
    config = _checked_cfg()

    from .rocketlauncher import (
        SKIP_GENERATE_CONFIG,
        generate_global_emulators_ini,
        generate_hs_main_menu,
        generate_rl_system_ini,
        generate_system_db_stubs,
        plan_hs_main_menu,
        plan_rl_system_ini,
        upsert_main_menu_system,
    )

    # Default to all systems when neither --system nor --all is given
    if not system and not all_systems:
        all_systems = True
    systems = _resolve_systems(config, system, all_systems)
    out_base = Path(output_dir) if output_dir else None

    # Filter out SpinDoctor-managed synthetic PCLauncher wheels and the
    # HyperSpin pseudo-system "Main Menu". These appear as database folders
    # (so get_systems() includes them) but must NOT be processed by
    # generate-config: their RL settings are written by fav/recent/stats
    # rebuild commands, and guess_emulator() returns "RetroArch" for them
    # (since they're not in EMULATOR_MAP), which would overwrite the correct
    # PCLauncher settings and break every launch from those wheels.
    skipped_managed = [s for s in systems if s in SKIP_GENERATE_CONFIG]
    systems = [s for s in systems if s not in SKIP_GENERATE_CONFIG]
    if skipped_managed:
        console.print(
            "[dim]Skipping SpinDoctor-managed / pseudo-systems "
            "(not overwritten by generate-config):[/dim] "
            + ", ".join(f"[cyan]{s}[/cyan]" for s in skipped_managed)
        )

    _print_dry_run(apply_changes)

    # ── backup helper ──────────────────────────────────────────────────────────
    # Mirrors the pattern in HyperspinDatabase.save(): copy the existing file
    # to <name>.<stamp>.bak before overwriting, so users can recover the
    # previous state if they need to. Returns the backup path or None when
    # the source didn't exist (new file) or we're writing to --output-dir
    # (the live file is untouched so no backup is needed).
    def _backup_if_exists(target: Path) -> Optional[Path]:
        """Copy *target* to a timestamped .bak file. Returns bak path or None."""
        if out_base or not target.exists():
            return None
        return _generate_config_backup(target, config)

    # Populated inside gen_rl block; read by the trailing summary at the end.
    _gen_rl_errors: list[tuple[str, str]] = []

    if gen_rl:
        console.print(
            f"\n[blue bold]RocketLauncher system INIs[/blue bold] "
            f"({len(systems)} systems)"
            + (f" [dim]— {len(skipped_managed)} managed/pseudo skipped[/dim]"
               if skipped_managed else "")
        )
        tbl = Table(box=box.SIMPLE, show_header=True)
        tbl.add_column("System", style="cyan")
        tbl.add_column("Emulator")
        if apply_changes:
            tbl.add_column("Written to")
            tbl.add_column("Backup")
        else:
            # Dry-run: show current Rom_Path vs what would be written so the
            # user can verify the ROM drive change before committing.
            tbl.add_column("Current Rom_Path")
            tbl.add_column("New Rom_Path")
            tbl.add_column("Status")

        for sys_name in systems:
            try:
                plans = plan_rl_system_ini(sys_name, config, out_base)
                baks: "list[Path]" = []
                if apply_changes:
                    generate_rl_system_ini(
                        sys_name, config, out_base,
                        backup=lambda ini: baks.append(_backup_if_exists(ini)),
                    )
            except (OSError, ValueError) as e:
                tbl.add_row(sys_name, "", *([f"[red]{escape(str(e))}[/red]", ""] if apply_changes
                                            else ["", "", f"[red]{escape(str(e))}[/red]"]))
                _gen_rl_errors.append((sys_name, str(e)))
                continue
            changed = [p for p in plans if p.changes]
            # The file RocketLauncher reads first, unless only the other one changes.
            plan = (changed or plans)[0]
            note = f" ({plan.note})" if plan.note else ""
            if apply_changes:
                if changed:
                    written_str = escape(", ".join(str(p.path) for p in changed))
                    bak_str = escape(", ".join(b.name for b in baks if b is not None))
                    if all(p.source is None for p in changed):
                        bak_str = "new"
                    bak_str = f"[dim]{bak_str}[/dim]"
                else:
                    kept = escape(", ".join(str(p.result) for p in plans))
                    written_str, bak_str = f"[dim]unchanged{note}: {kept}[/dim]", ""
                tbl.add_row(sys_name, escape(plan.emulator), written_str, bak_str)
            else:
                current = escape(plan.current or "")
                if plan.source is None:
                    current, status = "[dim](new)[/dim]", "[green]new[/green]"
                elif not changed:
                    current = f"[dim]{current}[/dim]"
                    status = f"[dim]preserved{note}[/dim]" if note else "[dim]no change[/dim]"
                else:
                    current, status = f"[yellow]{current}[/yellow]", "[green]update[/green]"
                tbl.add_row(sys_name, escape(plan.emulator), current, escape(plan.rom_path), status)
        console.print(tbl)

    if gen_menu:
        console.print("\n[blue bold]HyperSpin Main Menu[/blue bold]")
        db_base = out_base / "Databases" if out_base else config.databases_dir
        menu_target = db_base / "Main Menu" / "Main Menu.xml"
        wheels, dropped, listed = plan_hs_main_menu(systems, config, out_base)
        listed_names = {s.lower() for s in listed}
        on_menu = {s.lower() for s in wheels}
        left_out = [] if system else [s for s in systems if s.lower() not in on_menu]
        if system:
            # One system: the other wheels aren't this run's business.
            wheels, dropped = [*listed, *(s for s in systems if s.lower() not in listed_names)], []
        if system and len(wheels) == len(listed):
            console.print("  [dim]No change: the wheel is on the Main Menu already.[/dim]" if systems
                          else "  [dim]No change.[/dim]")
        else:
            if not apply_changes:
                console.print(f"  [dim]Would write:[/dim] {menu_target}")
            else:
                bak = _backup_if_exists(menu_target)
                if system:
                    p, _added = upsert_main_menu_system(systems[0], config, out_base, backup=False)
                else:
                    p = generate_hs_main_menu(systems, config, out_base, backup=False)
                console.print(f"  [green]✓[/green] Written: {p}")
                if bak:
                    console.print(f"  [dim]↳ Backed up previous: {bak}[/dim]")
                else:
                    console.print("  [dim]↳ New file (no previous version to back up)[/dim]")
            console.print(f"  [dim]↳ Lists {len(wheels)} wheel(s): " + escape(", ".join(wheels[:8]))
                          + (f" …+{len(wheels)-8}" if len(wheels) > 8 else "") + "[/dim]")
            new = [s for s in wheels if s.lower() not in listed_names]
            if listed and new:
                console.print("  [green]↳ New on the menu:[/green] " + escape(", ".join(new)))
            if dropped:
                console.print("  [yellow]↳ No longer on the menu (no database or game folder):[/yellow] "
                              + escape(", ".join(dropped)))
            if left_out:
                console.print("  [dim]↳ Left off, because they are commented out in the file: "
                              + escape(", ".join(left_out)) + "[/dim]")

    if gen_global:
        console.print("\n[blue bold]Global Emulators.ini[/blue bold]")
        if not apply_changes:
            rl_base = out_base or (Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None)
            if rl_base:
                target = rl_base / "Settings" / "Global Emulators.ini"
                action = "would overwrite" if (target.exists() and overwrite_global) else (
                    "exists — would skip" if target.exists() else "would create"
                )
                console.print(f"  [dim]{action}:[/dim] {target}")
            else:
                console.print("  [dim]rocketlauncher_dir not configured — skipping.[/dim]")
        else:
            try:
                # Back up before overwriting (only relevant when --overwrite-global
                # is passed; generate_global_emulators_ini skips by default).
                if overwrite_global and config.rocketlauncher_dir:
                    rl_base = out_base or Path(config.rocketlauncher_dir)
                    global_target = rl_base / "Settings" / "Global Emulators.ini"
                    _backup_if_exists(global_target)
                p, status = generate_global_emulators_ini(
                    config, out_base, overwrite=overwrite_global
                )
                if status == "skipped-exists":
                    console.print(
                        f"  [dim]Skipped (exists):[/dim] {p}  "
                        f"[dim](use --overwrite-global to replace)[/dim]"
                    )
                else:
                    console.print(f"  [green]✓[/green] {status}: {p}")
            except ValueError as e:
                console.print(f"  [red]{e}[/red]")
                _mark_failed()

    if gen_stubs:
        console.print("\n[blue bold]Database stubs[/blue bold]")
        if not apply_changes:
            console.print(f"  [dim]Would create stubs for:[/dim] {', '.join(systems)}")
        else:
            created = generate_system_db_stubs(systems, config, out_base)
            if created:
                for p in created:
                    console.print(f"  [green]+[/green] {p}")
            else:
                console.print("  [dim]All system databases already exist.[/dim]")

    # ── Trailing actionable summary ───────────────────────────────────────────
    if gen_rl and apply_changes and _gen_rl_errors:
        console.print(
            "\n[bold yellow]─── Actionable items ───────────────────────────────[/bold yellow]"
        )
        console.print(
            f"  [red]{len(_gen_rl_errors)} system(s) failed to write — "
            "fix the issue and re-run generate-config:[/red]"
        )
        for sys_name, err in _gen_rl_errors:
            console.print(f"  [red]✗[/red] [cyan]{sys_name}[/cyan]: {err}")
        _mark_failed()


# ─── mainmenu ─────────────────────────────────────────────────────────────────

@cli.group("mainmenu")
def mainmenu_group():
    """Inspect and edit the HyperSpin Main Menu (top-level system wheel).

    \b
    Subcommands:
      show       Render the current order with visibility flags.
      reorder    Move a system to a 1-indexed position.
      set-order  Put the whole menu in the order of a text file.
      up/down    Single-step a system.
      hide/show  Toggle the enabled flag (HyperSpin honors enabled="No").
      add/remove Add or remove a system entry.
      sort       Sort alphabetically, by manufacturer, or by year.
      edit       Interactive prompt loop with numbered list.

    All write commands are dry-run by default — pass --apply to commit.
    """


def _load_menu_or_exit(config: Config):
    from .mainmenu import load_main_menu
    menu = load_main_menu(config)
    if not menu.entries and not menu.xml_path.exists():
        err_console.print(
            f"[red]Main Menu not found:[/red] {menu.xml_path}\n"
            "Run [cyan]spindoctor generate-config[/cyan] first."
        )
        sys.exit(1)
    return menu


def _render_menu_table(menu, config) -> Table:
    from .mainmenu import system_exists_in_databases
    tbl = Table(box=box.SIMPLE, show_header=True)
    tbl.add_column("#", justify="right", style="dim", width=4)
    tbl.add_column("System", style="cyan")
    tbl.add_column("Status", width=8)
    tbl.add_column("In Databases", width=14)
    for i, entry in enumerate(menu.entries, start=1):
        status = (
            "[green]Visible[/green]" if entry.visible else "[yellow]Hidden[/yellow]"
        )
        present = system_exists_in_databases(config, entry.system)
        present_cell = "yes" if present else "[red]✗ missing[/red]"
        tbl.add_row(str(i), entry.system, status, present_cell)
    return tbl


def _save_with_message(menu, config, output_dir):
    from .mainmenu import save_main_menu
    out_dir = Path(output_dir) if output_dir else None
    path = save_main_menu(menu, config, output_dir=out_dir)
    console.print(f"[green]✓[/green] wrote {path}")


def _resolve_target(menu, system_or_index: str) -> str:
    """Allow either a system name or a 1-based index from the prompt."""
    s = system_or_index.strip()
    if s.isdigit():
        idx = int(s)
        if 1 <= idx <= len(menu.entries):
            return menu.entries[idx - 1].system
        raise click.UsageError(f"index out of range: {idx}")
    return s


@mainmenu_group.command("show")
@click.argument("system", required=False)
@click.option("--apply", is_flag=True,
              help="With SYSTEM: write changes (default: dry-run).")
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_show(system, apply, output_dir):
    """Render the menu, or unhide SYSTEM if one is given.

    \b
    With no argument: render a numbered table of systems and visibility.
    With SYSTEM: set the system's enabled flag to "Yes" (the inverse of hide).
    """
    from .mainmenu import discover_systems, show as _show

    config = _checked_cfg()
    menu = _load_menu_or_exit(config)

    if system:
        try:
            _show(menu, system)
        except KeyError:
            err_console.print(f"[red]not in Main Menu:[/red] {system}")
            sys.exit(1)
        _apply_or_preview(f"show: {system}", menu, config, output_dir, apply)
        return

    console.print(Panel(f" Main Menu — {len(menu.entries)} system(s) ",
                        style="bold blue"))
    console.print(_render_menu_table(menu, config))

    extras = discover_systems(config)
    if extras:
        console.print(
            "\n[bold]Systems found in Databases/ but not in the Main Menu:[/bold]"
        )
        for name in extras:
            console.print(f"  [yellow]·[/yellow] {name}")
        console.print(
            "\n[dim]Run[/dim] [cyan]spindoctor mainmenu add <system>[/cyan] "
            "[dim]to include them.[/dim]"
        )


def _note_dropped_comments(menu) -> None:
    from .mainmenu import drops_comments

    if drops_comments(menu):
        console.print("[yellow]![/yellow] Wheels move, so the comments in Main Menu.xml are removed.")


def _apply_or_preview(label: str, menu, config, output_dir, apply: bool):
    if not apply:
        console.print(f"[yellow][DRY RUN][/yellow] {label}")
        console.print(_render_menu_table(menu, config))
        _note_dropped_comments(menu)
        console.print(
            "[dim]Pass[/dim] [cyan]--apply[/cyan] [dim]to write changes.[/dim]"
        )
        return
    console.print(f"[green]applying:[/green] {label}")
    _note_dropped_comments(menu)
    _save_with_message(menu, config, output_dir)


def _run_menu_mutation(mutation, system, label, apply, output_dir, *args,
                       detailed_error=False):
    config = _checked_cfg()
    menu = _load_menu_or_exit(config)
    try:
        mutation(menu, system, *args)
    except (KeyError, ValueError) as exc:
        if isinstance(exc, KeyError):
            err_console.print(f"[red]not in Main Menu:[/red] {escape(system)}")
        elif detailed_error:
            err_console.print(f"[red]{exc}[/red]")
        else:
            raise
        sys.exit(1)
    _apply_or_preview(label, menu, config, output_dir, apply)


@mainmenu_group.command("reorder")
@click.argument("system")
@click.argument("position", type=int)
@click.option("--apply", is_flag=True, help="Write changes (default: dry-run).")
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_reorder(system, position, apply, output_dir):
    """Move SYSTEM to POSITION (1-indexed)."""
    from .mainmenu import reorder
    _run_menu_mutation(reorder, system, f"reorder {system} → {position}", apply, output_dir, position, detailed_error=True)


@mainmenu_group.command("up")
@click.argument("system")
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_up(system, apply, output_dir):
    """Move SYSTEM up by one slot."""
    from .mainmenu import move_up
    _run_menu_mutation(move_up, system, f"move up: {system}", apply, output_dir)


@mainmenu_group.command("down")
@click.argument("system")
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_down(system, apply, output_dir):
    """Move SYSTEM down by one slot."""
    from .mainmenu import move_down
    _run_menu_mutation(move_down, system, f"move down: {system}", apply, output_dir)


@mainmenu_group.command("hide")
@click.argument("system")
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_hide(system, apply, output_dir):
    """Hide SYSTEM (sets enabled=\"No\")."""
    from .mainmenu import hide
    _run_menu_mutation(hide, system, f"hide: {system}", apply, output_dir)


@mainmenu_group.command("add")
@click.argument("system")
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_add(system, apply, output_dir):
    """Append SYSTEM to the Main Menu (idempotent).

    For the four synthetic wheels (Favorites, Most Played, Recently Played,
    Recompiled) this also installs all bundled media assets (wheel logo,
    attract-mode music and video) to ``Media\\Main Menu\\`` and regenerates the
    RocketLauncher system settings files (``Settings/<system>.ini`` and
    ``Settings/<system>/Emulators.ini``) with ``Rom_Extension=ini`` so that
    RocketLauncher can find the PCLauncher placeholder ``.ini`` files.  Only
    missing media is installed: a picture, music, video, or theme that is there
    stays. To get SpinDoctor's own back, delete or move that file first.
    """
    from .mainmenu import MAIN_MENU_FOLDER, add_system
    from .rocketlauncher import (
        SKIP_GENERATE_CONFIG,
        fill_default_theme,
        generate_synthetic_system_ini,
        add_missing_wheel_click,
        install_bundled_system_assets,
        lacks_wheel_click,
        write_hyperspin_system_ini,
    )
    config = _checked_cfg()
    if system.strip().lower() == MAIN_MENU_FOLDER.lower():
        err_console.print("[red]Main Menu can't be on the main menu:[/red] it is the menu itself. Nothing was changed.")
        sys.exit(1)
    menu = _load_menu_or_exit(config)
    added = add_system(menu, system)
    if not added:
        console.print(f"[yellow]already on the menu:[/yellow] {system}")
        # Still install missing media and settings: the user may be calling
        # this to repair them.

    _apply_or_preview(f"add: {system}", menu, config, output_dir, apply)
    if output_dir:
        console.print("[dim]Staged Main Menu only; live settings and media were left unchanged.[/dim]")
        return

    # ── RL system settings for synthetic wheels ───────────────────────────────
    # Regenerate Settings/<system>.ini and Settings/<system>/Emulators.ini so
    # Rom_Extension=ini is always set in the [PCLauncher] emulator section.
    # RL reads Rom_Extension from the emulator section first; without it RL
    # falls back to Global Emulators.ini which may not carry Rom_Extension=ini,
    # causing "Cannot find Rom … with any provided Rom_Extension: zip|rar|7z|…"
    _synthetic_names = SKIP_GENERATE_CONFIG - {"Main Menu"}
    if system in _synthetic_names and config.rocketlauncher_dir and apply:
        rl_dir = Path(config.rocketlauncher_dir)
        sys_ini = generate_synthetic_system_ini(
            system, rl_dir, backup=lambda ini: _generate_config_backup(ini, config))
        folder_ini = rl_dir / "Settings" / system / "Emulators.ini"
        console.print(f"  [green]✓[/green] RL settings: {sys_ini}")
        console.print(f"  [green]✓[/green] RL settings: {folder_ini}")

    # ── Bundled media for synthetic wheels ────────────────────────────────────
    # Only the three registered synthetic systems have bundled assets; for all
    # other systems _install_asset returns "no_asset" which is suppressed.
    hs_dir = getattr(config, "hyperspin_dir", None)
    if not hs_dir:
        return

    # ── HyperSpin per-system settings INI ─────────────────────────────────────
    # HyperSpin needs Settings/<system>.ini to open the wheel as a sub-menu;
    # without it it reports "Cannot find <system>.ini" on selection.  The
    # synthetic-wheel rebuilds (fav/recent) already write this via
    # write_hyperspin_system_ini, but a wheel added only through `mainmenu add`
    # (notably Recompiled, which has no rebuild path) never did.  Idempotent:
    # only writes when the file is absent, so HyperHQ customizations survive.
    hs_ini_path = Path(hs_dir) / "Settings" / f"{system}.ini"
    if apply:
        written = write_hyperspin_system_ini(system, Path(hs_dir))
        if written is not None:
            console.print(f"  [green]✓[/green] HyperSpin settings: {written}")
    elif not hs_ini_path.exists():
        console.print(f"  [yellow]would write[/yellow] HyperSpin settings: {hs_ini_path}")
    # An INI an older version wrote has no wheel-click setting. Recompiled has
    # no rebuild, so adding it again is what repairs it.
    try:
        if apply:
            if add_missing_wheel_click(system, Path(hs_dir)) is not None:
                console.print(f"  [green]✓[/green] wheel click turned on: {hs_ini_path}")
        elif lacks_wheel_click(system, Path(hs_dir)):
            console.print(f"  [yellow]would turn on[/yellow] wheel click: {hs_ini_path}")
    except (OSError, UnicodeError) as e:
        console.print(f"  [yellow]wheel click setting not changed:[/yellow] {e}")

    # ── Default console theme ─────────────────────────────────────────────────
    # HyperSpin falls back to Media/<system>/Themes/default.zip for any game
    # without its own theme.  Drop in the bundled blank theme when absent so a
    # freshly added wheel's games still render a background/video instead of a
    # blank screen.  Idempotent — an existing default.zip is never touched.
    default_zip = Path(hs_dir) / "Media" / system / "Themes" / "default.zip"
    if apply:
        if fill_default_theme(Path(hs_dir), system) == "installed":
            console.print(f"  [green]✓[/green] default theme: {default_zip}")
    elif not default_zip.exists():
        console.print(f"  [yellow]would write[/yellow] default theme: {default_zip}")

    bundled = install_bundled_system_assets(
        Path(hs_dir),
        system,
        dry_run=not apply,
    )
    # Only print rows when at least one asset is registered (i.e. synthetic wheel)
    if any(status != "no_asset" for _, status in bundled.values()):
        grid = Table.grid(padding=(0, 2))
        _add_bundled_asset_rows(grid, bundled)
        console.print(grid)


@mainmenu_group.command("remove")
@click.argument("system")
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_remove(system, apply, output_dir):
    """Remove SYSTEM from the Main Menu."""
    from .mainmenu import remove_system
    config = _checked_cfg()
    menu = _load_menu_or_exit(config)
    if not remove_system(menu, system):
        console.print(f"[yellow]not on the menu:[/yellow] {system}")
        return
    _apply_or_preview(f"remove: {system}", menu, config, output_dir, apply)


@mainmenu_group.command("set-order")
@click.argument("order_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--rest", type=click.Choice(["error", "end"]), default="error",
              show_default=True,
              help="Systems on the menu that the file leaves out: stop and "
                   "list them, or keep them, in their current order, after "
                   "the listed ones.")
@click.option("--apply", is_flag=True, help="Write changes (default: dry-run).")
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_set_order(order_file, rest, apply, output_dir):
    """Put the menu in the order of ORDER_FILE, one system per line.

    \b
    Blank lines and lines starting with # are skipped. Names match
    case-insensitively; hidden systems stay hidden. Every name must be on
    the menu, and every system on the menu must be in the file unless
    --rest end.
    """
    from .mainmenu import read_order_file, set_order
    config = _checked_cfg()
    menu = _load_menu_or_exit(config)
    try:
        order = read_order_file(Path(order_file))
    except OSError as exc:
        err_console.print(f"[red]can't read {order_file}:[/red] {exc}")
        sys.exit(1)
    if not order:
        err_console.print(f"[red]no system names in {order_file}[/red]")
        sys.exit(1)
    try:
        at_end = set_order(menu, order, rest_at_end=(rest == "end"))
    except ValueError as exc:
        err_console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    if at_end:
        console.print(
            f"[yellow]kept after the listed ones:[/yellow] {', '.join(at_end)}"
        )
    _apply_or_preview(f"set-order from {order_file}", menu, config, output_dir, apply)


@mainmenu_group.command("sort")
@click.argument("strategy", type=click.Choice(["alpha", "manufacturer", "year"]))
@click.option("--apply", is_flag=True)
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_sort(strategy, apply, output_dir):
    """Sort the menu: alpha, manufacturer, or year."""
    from .mainmenu import sort_alphabetical, sort_by_field
    config = _checked_cfg()
    menu = _load_menu_or_exit(config)
    if strategy == "alpha":
        sort_alphabetical(menu)
    else:
        problem, missing = _sort_field_check(menu, strategy)
        if problem:
            err_console.print(f"[red]{problem}[/red]")
            sys.exit(1)
        if missing:
            console.print(
                f"[yellow]{len(missing)} system(s) have no {strategy} and "
                f"sort first:[/yellow] {', '.join(missing)}"
            )
        sort_by_field(menu, strategy)
    _apply_or_preview(f"sort: {strategy}", menu, config, output_dir, apply)


def _sort_field_check(menu, field_name):
    """Return ``(problem, missing)`` for sorting *menu* by *field_name*.

    HyperSpin's own Main Menu.xml lists names only, so on most cabinets no
    entry has a manufacturer or year, and sorting by one would quietly sort
    A-Z.  *problem* says so when no entry has the field; *missing* names
    the entries without it otherwise.
    """
    missing = [
        e.system for e in menu.entries if not (getattr(e, field_name) or "").strip()
    ]
    if menu.entries and len(missing) == len(menu.entries):
        return (
            f"No Main Menu entry has a {field_name}: HyperSpin's own Main Menu.xml "
            "lists names only, so this would just sort A-Z. Use 'sort alpha' for "
            "that, or 'reorder' to move wheels.",
            missing,
        )
    return None, missing


# A UTF-8 byte-order mark at the start of piped input.  Windows PowerShell 5.1
# sends one when $OutputEncoding is UTF-8.  Python reads a pipe in the ANSI
# code page, so the mark then arrives as "ï»¿" (cp1252), and every non-ASCII
# letter after it is just as garbled ("Pokémon" as "PokÃ©mon").
_PIPE_CODE_PAGES = ("cp1252",)


def _input_bom(line):
    """``(rest, code_page)`` for a first line that may start with a UTF-8 BOM.

    *code_page* is the encoding the UTF-8 input was misread as (``None`` when
    the mark was read correctly or there is none); the caller re-reads every
    line through it with :func:`_recode_piped`.
    """
    if line.startswith("\ufeff"):
        return line[1:], None
    pages = [getattr(sys.stdin, "encoding", None) or ""] + list(_PIPE_CODE_PAGES)
    for page in dict.fromkeys(p.lower() for p in pages if p):
        try:
            misread = "\ufeff".encode("utf-8").decode(page)
        except (LookupError, UnicodeError):
            continue
        if misread != "\ufeff" and line.startswith(misread):
            return line[len(misread):], page
    return line, None


def _recode_piped(line, code_page):
    """*line* as the UTF-8 it was before being misread as *code_page*.

    Raises :class:`ValueError` when it can't have been UTF-8, rather than
    letting a garbled name be saved.
    """
    try:
        return line.encode(code_page).decode("utf-8")
    except UnicodeError:
        raise ValueError(f"not UTF-8, as the byte-order mark said: {line}") from None


@mainmenu_group.command("edit")
@click.option("--output-dir", type=click.Path(), default=None)
def mainmenu_edit(output_dir):
    """Interactive editor — accept commands at a prompt and confirm on quit.

    \b
    Commands available at the prompt:
      up N            move row N up
      down N          move row N down
      move N to M     move row N to position M (1-indexed)
      hide N | show N toggle visibility for row N
      add NAME        append a new system
      remove N        delete row N
      sort alpha|manufacturer|year
      list            re-render the table
      q | quit        exit (prompts to save if dirty)

    Commands can also be piped in, one per line. If a piped command
    fails, nothing is saved.
    """
    from .mainmenu import (
        MAIN_MENU_FOLDER, add_system, hide, move_down, move_up, remove_system, reorder,
        show as _show, sort_alphabetical, sort_by_field,
    )
    config = _checked_cfg()
    menu = _load_menu_or_exit(config)
    dirty = False
    # Piped commands come from a script, not a person watching the table:
    # one that fails (a dropped "move N to M" shifts every later index) means
    # nothing is saved.
    scripted = not (sys.stdin is not None and sys.stdin.isatty())
    failed = []

    def render():
        console.print(_render_menu_table(menu, config))

    console.print(Panel(" Main Menu editor ", style="bold blue"))
    render()
    console.print(
        "[dim]commands: up N | down N | move N to M | hide N | show N | "
        "add NAME | remove N | sort alpha|manufacturer|year | list | q[/dim]"
    )

    def piped_failure(why):
        err_console.print(f"[red]{why}, so nothing was saved[/red]")
        sys.exit(1)

    first, code_page = True, None
    while True:
        try:
            line = click.prompt("mainmenu>", default="", show_default=False)
        except click.exceptions.Abort:
            if scripted and failed:
                piped_failure(f"{len(failed)} piped command(s) failed: {'; '.join(failed)}")
            if scripted and dirty:
                piped_failure("The piped commands ended without q")
            console.print("\n[yellow]Aborted.[/yellow]")
            return
        if first:
            line, code_page = _input_bom(line)
            first = False
        if code_page:
            try:
                line = _recode_piped(line, code_page)
            except ValueError as e:
                console.print(f"[red]{e}[/red]")
                failed.append(line.strip())
                continue
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0].lower()

        try:
            if cmd in {"q", "quit", "exit"}:
                break
            elif cmd == "list":
                render()
            elif cmd == "up" and len(parts) == 2:
                move_up(menu, _resolve_target(menu, parts[1]))
                dirty = True
                render()
            elif cmd == "down" and len(parts) == 2:
                move_down(menu, _resolve_target(menu, parts[1]))
                dirty = True
                render()
            elif cmd == "move" and len(parts) == 4 and parts[2].lower() == "to":
                target_sys = _resolve_target(menu, parts[1])
                reorder(menu, target_sys, int(parts[3]))
                dirty = True
                render()
            elif cmd == "hide" and len(parts) == 2:
                hide(menu, _resolve_target(menu, parts[1]))
                dirty = True
                render()
            elif cmd == "show" and len(parts) == 2:
                _show(menu, _resolve_target(menu, parts[1]))
                dirty = True
                render()
            elif cmd == "add" and len(parts) >= 2:
                name = " ".join(parts[1:])
                if name.lower() == MAIN_MENU_FOLDER.lower():
                    raise ValueError("Main Menu can't be on the main menu: it is the menu itself.")
                if add_system(menu, name):
                    dirty = True
                    render()
                else:
                    console.print(f"[yellow]already on the menu:[/yellow] {name}")
            elif cmd == "remove" and len(parts) == 2:
                target_sys = _resolve_target(menu, parts[1])
                if remove_system(menu, target_sys):
                    dirty = True
                    render()
            elif cmd == "sort" and len(parts) == 2:
                strat = parts[1].lower()
                if strat == "alpha":
                    sort_alphabetical(menu)
                elif strat in {"manufacturer", "year", "genre"}:
                    problem, _missing = _sort_field_check(menu, strat)
                    if problem:
                        console.print(f"[red]{problem}[/red]")
                        failed.append(line)
                        continue
                    sort_by_field(menu, strat)
                else:
                    console.print(f"[red]unknown sort:[/red] {strat}")
                    failed.append(line)
                    continue
                dirty = True
                render()
            else:
                console.print(f"[red]unrecognized command:[/red] {line}")
                failed.append(line)
        except (KeyError, ValueError, click.UsageError) as e:
            console.print(f"[red]{e}[/red]")
            failed.append(line)

    if scripted and failed:
        piped_failure(f"{len(failed)} piped command(s) failed: {'; '.join(failed)}")
    if not dirty:
        console.print("[dim]No changes.[/dim]")
        return
    _note_dropped_comments(menu)
    if not click.confirm("Save changes to Main Menu.xml?", default=True):
        console.print("[yellow]Discarded.[/yellow]")
        return
    _save_with_message(menu, config, output_dir)


# ─── wheel-start ──────────────────────────────────────────────────────────────

@cli.command("wheel-start")
@click.option("--system", "-s", "systems", multiple=True, metavar="NAME",
              help="A wheel (repeat for more). Default: every wheel on the main menu.")
@click.option("--all", "all_wheels", is_flag=True,
              help="Every wheel on the main menu. Needed with --set when no --system is given.")
@click.option("--set", "mode", default=None,
              type=click.Choice(WHEEL_START_MODES, case_sensitive=False),
              help="Where the wheels start: first = the first game, last = the game "
                   "it was on last time, random = a random game each time.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the change. Without it, shows what would change.")
def wheel_start(systems, all_wheels, mode, apply_changes):
    """Show or change where HyperSpin wheels start: first, last or random game.

    \b
    With no --set it shows each wheel. HyperSpin reads it from the wheel's
    Settings\\<System>.ini, [navigation] section: random_game=true starts on a
    random game (a different letter every time), use_last_game=true on the
    game it was on last time, and both false on the first game. --set writes
    those two keys and nothing else in the file; each file is backed up first.
    Close HyperSpin first: it writes these files itself.
    \b
    Examples:
      spindoctor wheel-start
      spindoctor wheel-start -s "Nintendo Entertainment System" --set first --apply
      spindoctor wheel-start --all --set last --apply
    """
    from . import wheel_start as ws

    if systems and all_wheels:
        raise click.UsageError("Pass --system or --all, not both.")
    if mode and not systems and not all_wheels:
        raise click.UsageError("Name the wheels to change with --system, or pass --all.")
    config = _cfg()
    if not config.hyperspin_dir:
        err_console.print("[red]hyperspin_dir is not set.[/red] Run: "
                          "spindoctor config set hyperspin_dir <path>")
        sys.exit(1)
    files = ws.settings_files(config)
    for name in systems:
        if name.lower() in ws.NOT_WHEELS:
            err_console.print(f"[red]{escape(name)} is not a game wheel:[/red] "
                              f"{escape(name)}.ini holds HyperSpin's own settings.", highlight=False)
            sys.exit(1)
        if mode and name.lower() not in files:
            path = Path(config.hyperspin_dir) / "Settings" / f"{name}.ini"
            err_console.print(f"[red]No HyperSpin settings file for {escape(name)}:[/red] "
                              f"{escape(str(path))}", highlight=False)
            sys.exit(1)
    try:
        rows = ws.overview(config, systems or None)
    except (OSError, ValueError, SyntaxError) as exc:   # XML parse errors are SyntaxErrors
        err_console.print(f"[red]Can't read the main menu:[/red] {escape(str(exc))}", highlight=False)
        sys.exit(1)
    if not rows:
        err_console.print("[yellow]No wheels on the main menu[/yellow] "
                          "(Databases\\Main Menu\\Main Menu.xml).")
        sys.exit(1)

    if not mode:
        tbl = Table(box=box.SIMPLE, title="Where each wheel starts")
        tbl.add_column("Wheel", style="cyan")
        tbl.add_column("Starts on")
        counts: dict = {}
        for row in rows:
            if row.path is None:
                tbl.add_row(escape(row.name), "[dim]no settings file[/dim]")
                continue
            if row.mode is None:
                tbl.add_row(escape(row.name), f"[red]can't read: {escape(row.error)}[/red]")
                continue
            counts[row.mode] = counts.get(row.mode, 0) + 1
            style = {"random": "yellow", "both": "red"}.get(row.mode)
            text = escape(ws.DESCRIPTIONS[row.mode])
            tbl.add_row(escape(row.name), f"[{style}]{text}[/{style}]" if style else text)
        console.print(tbl)
        console.print(", ".join(f"{counts[m]} {m}" for m in (*ws.MODES, "both") if m in counts)
                      or "[dim]No settings files.[/dim]", highlight=False)
        return

    mode = mode.lower()
    if apply_changes and ws.hyperspin_running():
        err_console.print("[red]HyperSpin is running.[/red] Close it first: HyperSpin "
                          "writes these settings files itself, so it could put the old "
                          "setting back.")
        sys.exit(1)
    changed = same = no_file = failed = 0
    backups = []
    verb = "" if apply_changes else "would change "
    for row in rows:
        label = escape(row.name)
        if row.path is None:        # only main-menu wheels get here (named ones were checked)
            no_file += 1
            console.print(f"  [dim]– {label}: no settings file[/dim]", highlight=False)
            continue
        if row.mode is None:
            failed += 1
            err_console.print(f"  [red]✗ {label}: {escape(row.error)}[/red]", highlight=False)
            continue
        if row.mode == mode:
            same += 1
            continue
        if apply_changes:
            try:
                result = ws.set_wheel_start(row.path, mode, config)
            except OSError as exc:
                failed += 1
                err_console.print(f"  [red]✗ {label}: {escape(str(exc))}[/red]", highlight=False)
                continue
            if result and result.backup:
                backups.append(result.backup)
        changed += 1
        console.print(f"  [green]~[/green] {verb}{label}: {escape(ws.DESCRIPTIONS[row.mode])} → "
                      f"{escape(ws.DESCRIPTIONS[mode])}", highlight=False)
    parts = [f"{changed} {'changed' if apply_changes else 'to change'}",
             f"{same} already start on {ws.DESCRIPTIONS[mode]}"]
    if no_file:
        parts.append(f"{no_file} with no settings file")
    if failed:
        parts.append(f"{failed} failed")
    console.print(", ".join(parts) + ".", highlight=False)
    if backups:
        console.print(f"[dim]Backed up first to {escape(str(backups[0].parent))}[/dim]",
                      highlight=False)
    if changed and not apply_changes:
        console.print("[yellow]Dry run:[/yellow] nothing written. Re-run with --apply.")
    elif changed:
        console.print("[dim]HyperSpin reads it the next time it starts.[/dim]")
    if failed:
        sys.exit(1)


# ─── rl-settings ──────────────────────────────────────────────────────────────

@cli.command("rl-settings")
@click.option("--restore", is_flag=True,
              help="Put the saved good copy back.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="With --restore: write it. Without it, shows what would change.")
def rl_settings_cmd(restore, apply_changes):
    """Check RocketLauncher's main settings file, or restore a good copy.

    \b
    Settings\\RocketLauncher.ini applies to every system, so when it is damaged
    no game starts. Rebuilding Favorites, Recently Played or Most Played saves
    a copy of it while it is in order. --restore puts that copy back and keeps
    the file it replaces. Close HyperSpin first.
    \b
    Examples:
      spindoctor rl-settings
      spindoctor rl-settings --restore --apply
    """
    from . import rl_settings as rs
    from .wheel_start import hyperspin_running

    if apply_changes and not restore:
        raise click.UsageError("--apply goes with --restore.")
    config = _cfg()
    if not config.rocketlauncher_dir:
        err_console.print("[red]rocketlauncher_dir is not set.[/red] Run: "
                          "spindoctor config set rocketlauncher_dir <path>")
        sys.exit(1)
    path = rs.settings_path(config.rocketlauncher_dir)
    copy = rs.good_copy_path(config.rocketlauncher_dir)
    console.print(escape(str(path)), highlight=False)
    try:
        lines = rs.check(config).lines()
    except OSError as exc:
        lines = [f"can't read it: {exc}"]
    for line in lines:
        console.print(f"  [red]✗[/red] {escape(line)}", highlight=False)
    if not lines:
        console.print("  [green]✓[/green] in order")
    if copy.exists():
        saved = datetime.fromtimestamp(copy.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        console.print(f"  [dim]good copy: {escape(str(copy))} (saved {saved})[/dim]", highlight=False)
    else:
        console.print("  [dim]no good copy yet: rebuilding Favorites, Recently Played or "
                      "Most Played saves one[/dim]")
    if not restore:
        if lines and copy.exists():
            console.print("Put the good copy back with: spindoctor rl-settings --restore --apply")
        if lines:
            sys.exit(1)
        return
    if not lines:
        console.print("Nothing to restore.")
        return
    if not copy.exists():
        err_console.print("[red]There is no good copy to restore.[/red]")
        sys.exit(1)
    if not apply_changes:
        console.print("[yellow]Dry run:[/yellow] nothing written. Re-run with --apply.")
        return
    if hyperspin_running():
        err_console.print("[red]HyperSpin is running.[/red] Close it first: RocketLauncher "
                          "writes this file at every launch.")
        sys.exit(1)
    try:
        kept = rs.restore(config)
    except OSError as exc:
        err_console.print(f"[red]Not restored:[/red] {escape(str(exc))}", highlight=False)
        sys.exit(1)
    console.print("[green]✓[/green] Restored the good copy.")
    if kept:
        console.print(f"[dim]The replaced file is kept at {escape(str(kept))}[/dim]", highlight=False)


# ─── play-times ───────────────────────────────────────────────────────────────

@cli.command("play-times")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the fix. Without it, shows what would change.")
def play_times_cmd(apply_changes):
    """Stop RocketLauncher losing play times, and repair the lost ones.

    \b
    When a game fails to start, RocketLauncher wipes its saved play time, and
    the time stays blank after that. This changes RocketLauncher's
    Lib\\Statistics.ahk so a failed launch saves nothing, and sets blank times
    to 0 so they count again. Files are backed up first. A script version
    SpinDoctor doesn't know is left alone. Run it again after updating
    RocketLauncher.
    \b
    Examples:
      spindoctor play-times
      spindoctor play-times --apply
    """
    from . import play_time_fix as ptf
    from ._testrun import ActiveRunError, refuse_during_test_run
    from ._wheels import synthetic_names
    from .statsclear import rocketlauncher_running

    config = _cfg()
    if not config.rocketlauncher_dir:
        err_console.print("[red]rocketlauncher_dir is not set.[/red] Run: "
                          "spindoctor config set rocketlauncher_dir <path>")
        sys.exit(1)
    if apply_changes:
        if rocketlauncher_running():
            err_console.print("[red]RocketLauncher is running.[/red] Close the game first: "
                              "RocketLauncher saves its statistics when the game closes.")
            sys.exit(1)
        try:
            refuse_during_test_run("repair play times")
        except ActiveRunError as exc:
            err_console.print(f"[red]Not changed:[/red] {escape(str(exc))}")
            sys.exit(1)
    plan = ptf.plan(config.rocketlauncher_dir, shortcut_wheels=synthetic_names(config))
    console.print(escape(str(ptf.script_path(config.rocketlauncher_dir))), highlight=False)
    console.print({
        ptf.FIXED: "  [green]✓[/green] keeps play times when a game fails to start",
        ptf.NEEDS_FIX: "  [red]✗[/red] a game that fails to start loses its saved play time",
        ptf.UNKNOWN: "  [yellow]?[/yellow] not a version SpinDoctor knows, so it is left alone",
        ptf.MISSING: "  [yellow]?[/yellow] not found",
    }[plan.script])
    console.print(escape(str(ptf.statistics_dir(config.rocketlauncher_dir))), highlight=False)
    for game in plan.games:
        console.print(f"  [red]✗[/red] blank play time: {escape(game)}", highlight=False)
    for change in plan.statistics:
        if not change.games:
            console.print(f"  [red]✗[/red] blank total: {escape(change.path.name)}", highlight=False)
    for path in plan.mixed_up:
        console.print(f"  [yellow]![/yellow] {escape(path.name)} has part of another file in it. "
                      "Restore it from a backup; it is left alone.", highlight=False)
    for line in plan.unreadable:
        console.print(f"  [yellow]![/yellow] can't read {escape(line)}", highlight=False)
    if not (plan.statistics or plan.mixed_up or plan.unreadable):
        console.print("  [green]✓[/green] no blank play times")
    if not plan.changes:
        console.print("Nothing to change.")
        return
    if not apply_changes:
        console.print("[yellow]Dry run:[/yellow] nothing written. Re-run with --apply.")
        return
    try:
        backup = ptf.apply(plan)
    except OSError as exc:
        err_console.print(f"[red]Not finished:[/red] {escape(str(exc))}", highlight=False)
        sys.exit(1)
    console.print(f"[green]✓[/green] Changed {len(plan.changes)} "
                  f"file{'' if len(plan.changes) == 1 else 's'}.")
    console.print(f"[dim]The originals are in {escape(str(backup))}[/dim]", highlight=False)


# ─── doctor ───────────────────────────────────────────────────────────────────

@cli.command("doctor")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Apply safe, idempotent repairs (default: read-only diagnosis). "
                   "Repairs include: pruning stale match cache, creating missing "
                   "media folders, regenerating Global Emulators.ini if missing, "
                   "and writing missing per-wheel HyperSpin Settings INIs and "
                   "default console themes. Never deletes ROMs/DBs/media.")
def doctor(apply_changes):
    """Self-diagnose: paths, binaries, DB integrity, cache hygiene, integrations.

    Pass --apply to perform safe, idempotent repairs.
    """
    from rich.segment import Segments
    from rich.tree import Tree
    from ._findings import count
    from .health import Status, run_health_checks

    config = _cfg()
    console.print("[dim]Checking. A large library can take several minutes.[/dim]")
    report = run_health_checks(
        config, fix=apply_changes,
        on_slow=lambda name: console.print(f"[dim]  still checking: {name}[/dim]"),
    )

    icon_for = {
        Status.OK: "[green]✓[/green]",
        Status.WARN: "[yellow]⚠[/yellow]",
        Status.FAIL: "[red]✗[/red]",
        Status.INFO: "[dim]i[/dim]",
    }

    tree = Tree("[bold]SpinDoctor health[/bold]")

    def render(check, parent):
        # Names, INI sections and folders go in as text: "[mame]" is no markup.
        label = f"{icon_for[check.status]} [bold]{escape(check.name)}[/bold]"
        if check.detail:
            label += f"  [dim]·[/dim] {escape(check.detail)}"
        node = parent.add(label)
        if check.fix and not apply_changes:
            node.add(f"[dim]fix:[/dim] {escape(check.fix)}")
        for ch in check.children:
            render(ch, node)

    for c in report.checks:
        render(c, tree)

    # A tree cuts its lines at the console's width, and with them the end of a
    # path or of a fix. Drawn wider, the terminal or the window wraps them.
    console.print(Segments(console.render(tree, console.options.update(width=100_000, no_wrap=True))))

    if report.fixes_applied:
        console.print("\n[green bold]Fixes applied:[/green bold]")
        for f in report.fixes_applied:
            console.print(f"  [green]+[/green] {escape(f)}")

    overall = report.overall()
    console.print(
        f"\nOverall: {icon_for[overall]} "
        f"[bold]{overall.value.upper()}[/bold]"
    )
    _print_closing_lines(
        [count(report.count(Status.FAIL), "check failed", "checks failed")],
        [count(report.count(Status.WARN), "warning", "warnings")],
    )
    if overall == Status.FAIL:
        sys.exit(2)


@cli.command("self-doctor")
@click.option(
    "--fix", is_flag=True,
    help="Delete stale rescue copies and orphan .part files older than "
         "the documented thresholds (30 days / 7 days). Never touches "
         "config.json, current backups, manifests, or the metadata cache.",
)
def self_doctor(fix):
    """Diagnose SpinDoctor's own state (not the cabinet library).

    `spindoctor doctor` checks the library. This command checks the
    state SpinDoctor accumulates inside `~/.spindoctor/` — orphan
    backup folders, corrupt-config rescue copies, manifest dirs,
    expired metadata cache, leftover `.part` files. Read-only by
    default; pass `--fix` to clean up the categories explicitly
    flagged as safe to delete.
    """
    from .self_doctor import Status as _S, render_report, run_self_checks

    config = _cfg()
    report = run_self_checks(config, fix=fix)
    render_report(report, console)
    if report.overall() == _S.FAIL:
        sys.exit(2)


# ─── test ─────────────────────────────────────────────────────────────────────

_TEST_STYLE = {"PASS": "green", "WARN": "yellow", "FAIL": "red", "SKIPPED": "dim"}


def _print_test_plan(plan, verbose: bool) -> None:
    """The picked games, each with its file check.  Long plans list only the
    games that won't launch, plus a count per wheel."""
    for system, why in plan.skipped_systems:
        console.print(f"[dim]Skipping wheel {escape(system)}: {escape(why)}[/dim]")
    for name, why in plan.unmatched:
        console.print(f"[yellow]Nothing to test for \"{escape(name)}\":[/yellow] {escape(why)}.")
    if not plan.games:
        return
    show = plan.games if verbose or len(plan.games) <= 60 else [g for g in plan.games if not g.launch]
    # One line per game, not a table: reasons are long and must not wrap.
    for g in show:
        if g.launch:
            console.print(f"  [green]ready[/green]  {escape(g.system)} > {escape(g.game)}")
        else:
            console.print(f"  [dim]skip[/dim]   {escape(g.system)} > {escape(g.game)}: {escape(g.reason)}")
            if verbose and g.fix:
                console.print(f"         [dim]fix:[/dim] {escape(g.fix)}")
        for note in filter(None, g.doctor.split("; ")):
            console.print(f"         [yellow]doctor:[/yellow] {escape(note)}")
    if len(show) < len(plan.games):
        per: dict[str, list[int]] = {}
        for g in plan.games:
            counts = per.setdefault(g.system, [0, 0])
            counts[0 if g.launch else 1] += 1
        for system, (ready, skip) in per.items():
            console.print(f"  {escape(system)}: {ready} ready, {skip} skipped")
        console.print("[dim]Add --verbose to list every game.[/dim]")


def _print_test_recovery(report, out=None) -> None:
    out = out or console
    out.print(f"[yellow]Finished an interrupted test run:[/yellow] {escape(str(report.run_dir))}")
    if report.closed:
        out.print(f"  Closed: {escape(', '.join(report.closed))}")
    for msg in report.messages:
        out.print(f"  {escape(msg)}")


@cli.command("test")
@click.option("--system", "-s", "systems", multiple=True,
              help="Wheel to test (repeatable). Naming a skipped wheel launches it anyway.")
@click.option("--all-systems", is_flag=True, help="Every Main Menu wheel except skipped ones.")
@click.option("--genre", "genres", multiple=True,
              help="Only games of this genre: the whole genre, ignoring case; * and ? "
                   "wildcards (e.g. \"Shoot*\"). Repeatable. Without --system, searches every wheel.")
@click.option("--game", "-g", "games", multiple=True,
              help="Only these games (* and ? wildcards). Repeatable. A name without wildcards is always "
                   "tested; --count and --per-system pick from what the wildcards match.")
@click.option("--all", "all_games", is_flag=True, help="Every matching game of the picked wheels.")
@click.option("--count", type=click.IntRange(1), default=None, help="N random games in total.")
@click.option("--per-system", type=click.IntRange(1), default=None,
              help="N random games per wheel (default: test_per_system, 3).")
@click.option("--seed", type=int, default=None, help="Seed for the random picks, to repeat them.")
@click.option("--include-skipped", is_flag=True,
              help="Also launch skipped wheels and PCLauncher games.")
@click.option("--seconds", type=click.IntRange(1, 3600), default=None,
              help="How long each game runs before it is judged (default: test_game_seconds, 20).")
@click.option("--resume", is_flag=True,
              help="Carry on the newest run that didn't finish, with that run's --seconds, --cleanup, and "
                   "HyperSpin options unless you give others.")
@click.option("--only-failed", is_flag=True,
              help="Launch again the games that failed in the newest run with results.")
@click.option("--recover", "recover_only", is_flag=True,
              help="Finish a run that was stopped or killed: close what it left open and take its "
                   "launch out of the play statistics. Runs right away, even without --apply.")
@click.option("--list-runs", is_flag=True, help="List past runs, newest first.")
@click.option("--json", "as_json", is_flag=True, help="Print the plan or the results as JSON.")
@click.option("--verbose", "-v", is_flag=True, help="List every picked game.")
@click.option("--with-hyperspin", is_flag=True,
              help="Open HyperSpin first and judge its startup; close it at the end.")
@click.option("--play-intro", is_flag=True,
              help="With --with-hyperspin: let HyperSpin's intro video play instead of skipping it.")
@click.option("--leave-hyperspin-open", is_flag=True,
              help="With --with-hyperspin: don't close HyperSpin when the run ends.")
@click.option("--cleanup", "cleanup_mode", type=click.Choice(["report", "remove", "off"]), default=None,
              help="Files the games create: list them (report), back them up and delete "
                   "them (remove), or don't look (off). Default: test_cleanup (report).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Launch the games. Without it, only list them with their file check.")
def game_test_cmd(systems, all_systems, genres, games, all_games, count, per_system, seed,
                  include_skipped, seconds, resume, only_failed, recover_only, list_runs,
                  as_json, verbose, with_hyperspin, play_intro, leave_hyperspin_open, cleanup_mode,
                  apply_changes):
    """Launch games through RocketLauncher, the way HyperSpin does, and judge them.

    Each game runs for --seconds, then SpinDoctor looks for what went wrong:
    the game didn't start or closed by itself, an error pop-up, a Windows
    crash report, "not responding", errors in RocketLauncher's log, or a
    black screen. It takes a screenshot, closes the game with the system's
    exit key and moves on. RocketLauncher's play statistics are put back
    after every game, so test launches stay out of Recently Played and
    Most Played.

    Without --apply nothing is launched: the picked games are listed with
    the same file check `doctor` does. Windows only for --apply.

    \b
    Examples:
      spindoctor test --system "Nintendo Entertainment System" --all
      spindoctor test --genre Shooter --count 8 --apply
      spindoctor test --all-systems --per-system 3 --apply
      spindoctor test --all-systems --per-system 3 --with-hyperspin --apply
      spindoctor test --resume --apply

    Each run folder has a report.html; --with-hyperspin opens HyperSpin first
    and judges its startup.
    """
    from . import _testrun, gamecapture, gametest
    from .playtime import format_duration

    config = _cfg()
    root = _testrun.tests_dir(config)
    if list_runs:
        runs = gametest.list_runs(root)
        if as_json:
            click.echo(json.dumps([{"run_dir": str(d), **info} for d, info in runs], indent=2))
            return
        if not runs:
            console.print(f"No test runs in {escape(str(root))}.")
            return
        table = Table(box=box.SIMPLE)
        for col in ("Run", "Started", "State", "Results"):
            table.add_column(col)
        for d, info in runs:
            damaged = []
            rows = gametest.read_csv(d / "results.csv", damaged)
            tally = {}
            for r in rows:
                tally[r.get("Status", "")] = tally.get(r.get("Status", ""), 0) + 1
            state = ("finished" if info.get("finished") else
                     "interrupted" if info.get("interrupted") else "not finished")
            table.add_row(escape(d.name), escape(str(info.get("started", ""))), state,
                          ", ".join([f"{v} {k.lower()}" for k, v in sorted(tally.items())]
                                    + ([gametest.damaged_lines(len(damaged))] if damaged else [])))
        console.print(table)
        console.print(f"[dim]{escape(str(root))}[/dim]")
        return
    if not config.hyperspin_dir or not config.rocketlauncher_dir:
        err_console.print("[red]Set hyperspin_dir and rocketlauncher_dir first[/red] "
                          "([cyan]spindoctor config set[/cyan]).")
        sys.exit(1)
    windows = sys.platform == "win32"
    platform = gametest.WindowsPlatform() if windows and (apply_changes or recover_only) else None

    if recover_only:
        try:
            report = gametest.recover(config, platform)
        except _testrun.ActiveRunError as exc:
            err_console.print(f"[red]{escape(str(exc))}[/red]")
            sys.exit(1)
        if report is None:
            console.print("No interrupted test run to finish.")
        else:
            _print_test_recovery(report)
        return

    # With --json, stdout holds the JSON and nothing else.
    notes = err_console if as_json else console

    def nothing_to_do(message: str) -> None:
        notes.print(message)
        if as_json:
            click.echo(json.dumps(
                {"run_dir": None, "finished": True, "counts": {}, "results": []} if apply_changes
                else {"games": [], "skipped_systems": []}, indent=2))

    run_dir = None
    about = ""      # which run is carried on
    selection = {"systems": list(systems), "all_systems": all_systems, "genres": list(genres),
                 "games": list(games), "all": all_games, "count": count,
                 "per_system": per_system, "seed": seed, "include_skipped": include_skipped}
    if resume:
        unfinished = [(d, info) for d, info in gametest.list_runs(root) if not info.get("finished")]
        if not unfinished:
            nothing_to_do("There's no unfinished test run to resume.")
            return
        run_dir, info = unfinished[0]
        damaged = []
        plan = gametest.plan_from_rows(gametest.read_csv(run_dir / "plan.csv", damaged))
        done = {(r["System"], r["Game"]) for r in gametest.read_csv(run_dir / "results.csv", damaged)}
        seconds = seconds or info.get("seconds")
        cleanup_mode = cleanup_mode or gametest.saved_cleanup(info) or None
        with_hyperspin = with_hyperspin or bool(info.get("with_hyperspin"))
        play_intro = play_intro or bool(info.get("play_intro"))
        leave_hyperspin_open = leave_hyperspin_open or bool(info.get("leave_hyperspin_open"))
        todo = gametest.Plan([g for g in plan.games if (g.system, g.game) not in done])
        about = gamecapture.describe_run(run_dir, info)
        notes.print(f"Resuming test run {escape(run_dir.name)} ({escape(about)}): {len(todo.to_launch)} of "
                    f"{len(plan.to_launch)} games left.")
        if damaged:
            notes.print(f"[yellow]Left out {gametest.damaged_lines(len(damaged))} in its files:[/yellow] "
                        "a game whose result is missing is tested again.")
        if not todo.to_launch:
            if apply_changes:
                gamecapture.close_run(run_dir)
            nothing_to_do("Every game of it has a result" + (", so it counts as finished now." if apply_changes
                                                            else "."))
            return
    elif only_failed:
        # The newest run that launched anything, as the PowerShell tester did.
        latest = None
        for d, _info in gametest.list_runs(root):
            rows = gametest.read_csv(d / "results.csv")
            if any(r.get("Status") != gametest.SKIPPED for r in rows):
                latest = (d, rows)
                break
        if latest is None:
            nothing_to_do("No earlier test run launched any games.")
            return
        failed = [(r["System"], r["Game"]) for r in latest[1] if r.get("Status") == gametest.FAIL]
        if not failed:
            nothing_to_do(f"Nothing failed in the newest run ({escape(latest[0].name)}).")
            return
        notes.print(f"Re-testing {len(failed)} game{'' if len(failed) == 1 else 's'} that failed in run "
                    f"{escape(latest[0].name)}.")
        todo = plan = gametest.recheck(config, failed)
        selection = {"only_failed": latest[0].name}
    else:
        try:
            todo = plan = gametest.pick_games(
                config, systems=list(systems), all_systems=all_systems, genres=list(genres),
                games=list(games), all_games=all_games, count=count, per_system=per_system,
                seed=seed, include_skipped=include_skipped)
        except gametest.PlanError as exc:
            err_console.print(f"[red]{escape(str(exc))}[/red]")
            sys.exit(1)

    settings = gametest.settings_from_config(config, seconds)
    takes = gametest.about_seconds(len(todo.to_launch), settings)
    if not apply_changes:
        if as_json:
            click.echo(json.dumps({
                "games": gametest.plan_rows(todo),
                "skipped_systems": [{"system": s, "reason": r} for s, r in plan.skipped_systems],
                "unmatched": [{"game": g, "reason": r} for g, r in plan.unmatched],
                "about_seconds": takes, "cleanup": cleanup_mode or config.test_cleanup, "resumes": about,
            }, indent=2))
            return
        _print_test_plan(todo, verbose)
        console.print(
            f"\n[yellow bold][DRY RUN][/yellow bold] Nothing was launched: {len(todo.to_launch)} "
            f"of {len(todo.games)} picked games are ready"
            + (f" (about {format_duration(takes)})" if takes else "")
            + ". Re-run with [cyan]--apply[/cyan] to launch them."
        )
        return

    if not windows:
        err_console.print("[red]Launch tests need Windows: RocketLauncher only runs there.[/red]")
        sys.exit(1)
    rl_exe = Path(config.rocketlauncher_dir) / "RocketLauncher.exe"
    if not rl_exe.is_file():
        err_console.print(f"[red]RocketLauncher.exe not found:[/red] {escape(str(rl_exe))}")
        sys.exit(1)
    try:
        report = gametest.recover(config, platform)
    except _testrun.ActiveRunError as exc:
        err_console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    if report is not None:
        _print_test_recovery(report, notes)
    if gametest.rocketlauncher_running(platform):
        err_console.print("[red]RocketLauncher is already running (a game is open).[/red] "
                          "Close it and run the test again.")
        sys.exit(1)
    if not as_json:
        _print_test_plan(todo, verbose)
    if not todo.to_launch:
        nothing_to_do("Nothing to launch: no games matched, or none of them can launch.")
        return
    if not as_json:
        console.print(
            f"\n{len(todo.to_launch)} game{'' if len(todo.to_launch) == 1 else 's'} to launch, about "
            f"{format_duration(takes)}. "
            "Games open full screen, so leave the cabinet alone while this runs.\n"
            "To stop: Ctrl+C here, or create a file named stop-request in the run folder (stop-after-game "
            "lets the open game finish its test first). "
            "[cyan]spindoctor test --resume --apply[/cyan] carries on."
        )

    def show(number, total, item, result, left):
        if as_json:
            return
        style = _TEST_STYLE.get(result.status, "")
        console.print(
            f"[{number:>5}/{total}] {escape(item.system)} > {escape(item.game)}  "
            f"[{style}]{result.status}[/{style}]  {escape(result.reason)}  "
            f"[dim]({result.seconds}s, {format_duration(int(left))} left)[/dim]"
        )

    def show_hyperspin(hs):
        if as_json:
            return
        style = _TEST_STYLE.get(hs["status"], "")
        console.print(f"HyperSpin: [{style}]{hs['status']}[/{style}]  {escape(hs['reason'])}")
        for line in hs["details"][:5]:
            console.print(f"  [dim]log:[/dim] {escape(line)}")

    try:
        summary = gametest.run_plan(config, plan, settings, platform, run_dir=run_dir,
                                    selection=selection, on_result=show,
                                    with_hyperspin=with_hyperspin, play_intro=play_intro,
                                    leave_hyperspin_open=leave_hyperspin_open,
                                    on_hyperspin=show_hyperspin, cleanup=cleanup_mode,
                                    run_info={"with_hyperspin": with_hyperspin, "play_intro": play_intro,
                                              "leave_hyperspin_open": leave_hyperspin_open})
    except KeyboardInterrupt:
        err_console.print("\n[yellow]Stopped.[/yellow] The play statistics are back; "
                          "[cyan]spindoctor test --resume --apply[/cyan] carries on.")
        sys.exit(130)
    if as_json:
        click.echo(json.dumps({
            "run_dir": str(summary.run_dir), "finished": summary.finished,
            "counts": summary.counts,
            "results": gametest.read_csv(summary.run_dir / "results.csv"),
        }, indent=2))
    else:
        c = summary.counts
        console.print(
            f"\nLaunched {summary.launched}: [green]{c.get('PASS', 0)} passed[/green], "
            f"[yellow]{c.get('WARN', 0)} warnings[/yellow], [red]{c.get('FAIL', 0)} failed[/red]"
            f"{', ' + str(c.get('SKIPPED', 0)) + ' skipped' if c.get('SKIPPED') else ''}."
        )
        if not summary.finished:
            console.print("The run stopped early. [cyan]spindoctor test --resume --apply[/cyan] carries on.")
        console.print(f"Results: {escape(str(summary.run_dir))}")
        clean = gametest.read_run(summary.run_dir).get("cleanup")
        if clean:
            if not clean["found"]:
                console.print("The games created no new files." if clean["roots"] else
                              "Didn't look for new files: the cabinet is inside a folder the cleanup skips.")
            elif clean["mode"] == "remove":
                console.print(f"Removed {clean['removed']} new file(s) and folder(s) the games created "
                              f"(backed up to {escape(clean['backup_dir'])}).")
            else:
                console.print(f"The games created {clean['found']} new file(s) and folder(s), left in place "
                              "(see cleanup.csv; --cleanup remove backs them up and deletes them).")
            if clean["left"]:
                console.print(f"[yellow]{clean['left']} were left in place; see cleanup.csv.[/yellow]")
            if clean.get("cut_short"):
                console.print("[yellow]The run was stopped before every folder was checked, so new files may be "
                              "missing from that.[/yellow]")
        console.print(f"Report:  {escape(str(summary.run_dir / 'report.html'))}")
    if summary.counts.get("FAIL"):
        sys.exit(2)


# ─── ledblinky ────────────────────────────────────────────────────────────────

@cli.group("ledblinky")
def ledblinky_group():
    """Generate and audit LEDBlinky controls.ini / Colors.ini.

    \b
    Subcommands:
      generate       Add missing controls.ini / Colors.ini entries for the wheel games
      setup          Run generate + colors sync-players in one step (MAME)
      audit          Audit wheel game → controls.ini / Colors.ini coverage
      prune          Remove entries for games in no wheel (kept in SpinDoctor's library)
      inspect-rom    Show what LEDBlinky would see for one ROM (diagnostic)
      check          Check LEDBlinky compatibility with HyperSpin
      fix            Fix LEDBlinky compatibility issues
      patch-settings Patch Settings.ini animations and suppress unused-button flash
      fill-defaults  Add default Colors.ini entries for ROMs with no LED mapping
      admin-buttons  Set per-button admin/cabinet colors across all ROM sections
      admin-leds     In-game admin LED buttons (show/set/randomize/add/remove) in the XML
      colors         Manage named color definitions (list / edit / normalize)
      lwax           Build raw .lwax LED animation files (fade / batch library)
    """


def _ledblinky_targets(config, system, all_roms, warnings=None):
    """The ROM names ``ledblinky generate`` / ``setup`` / ``audit`` work on.

    Returns ``(names, scope, listxml, label, empty_message)``. By default the
    games in every wheel that uses MAME ROM names (or in *system*'s wheel),
    plus their parent ROMs; *scope* is the
    :class:`~spindoctor.ledblinky_library.WheelScope`. With *all_roms*, every
    ROM file in ``<roms_dir>\\<system>`` (default MAME) plus every entry in
    SpinDoctor's LEDBlinky library, so ``generate --all-roms`` undoes a
    prune, and *scope* is None. *listxml* is MAME's data, loaded once for the
    caller to pass on.
    """
    from .ledblinky import load_listxml_all, load_listxml_for_system

    # One wheel: its own MAME build. Every wheel: each build's data, merged.
    listxml = (load_listxml_for_system(config, system, warnings=warnings) if system
               else load_listxml_all(config, warnings=warnings))
    if all_roms:
        from .audit import find_system_roms
        from .ledblinky_library import Library

        sysname = system or "MAME"
        rom_dir = Path(config.roms_dir) / sysname
        # Where RocketLauncher looks, so every format it launches counts.
        roms = find_system_roms(sysname, config).roms
        names = {name.lower(): name for name in roms}
        lib = Library()
        stored = 0
        for raw in (lib.controls, lib.colors):
            for low in raw.entries():
                if low not in names:
                    names[low] = raw.spelling(low)
                    stored += 1
        label = f"{len(roms)} ROM files in {rom_dir}"
        if stored:
            label += f", plus {stored} more in SpinDoctor's library"
        return (sorted(names.values(), key=str.lower), None, listxml, label,
                f"[yellow]No ROMs found for system [cyan]{sysname}[/cyan] in [cyan]{rom_dir}[/cyan].[/yellow] "
                "Drop ROM files there and re-run.")
    from .ledblinky_library import wheel_scope

    scope = wheel_scope(config, system=system, listxml=listxml)
    if system:
        empty = (f"[yellow]No games found in the [cyan]{system}[/cyan] wheel "
                 f"([cyan]{config.databases_dir / system}[/cyan]).[/yellow]")
    else:
        empty = ("[yellow]No wheel uses MAME ROM names[/yellow]: no database folder has MAME in its "
                 "name, and no wheel's default emulator is MAME, HBMAME or Zinc. "
                 "Use --all-roms to work from the MAME ROM folder instead.")
    label = (f"{len(scope.games)} games in {len(scope.systems)} "
             f"wheel{'s' if len(scope.systems) != 1 else ''}, plus {len(scope.parents)} parent ROMs")
    return scope.names(), scope, listxml, label, empty


def _print_sync_player_counts(result, verbose, detail_verb):
    verb = "would update" if result.dry_run else "updated"
    keys_detail = f"[cyan]{result.keys_added}[/cyan] added"
    if result.keys_overwritten:
        keys_detail += f", [yellow]{result.keys_overwritten}[/yellow] replaced"
    console.print(
        f"  ROMs {verb:16s}: [green]{result.roms_updated}[/green]"
        f"  ({keys_detail})"
    )
    console.print(
        f"  ROMs skipped (already complete) : [dim]{result.roms_skipped_complete}[/dim]"
    )
    console.print(
        f"  ROMs skipped (no controls.ini)  : [dim]{result.roms_skipped_no_controls}[/dim]"
    )

    if verbose and result.details:
        _SAMPLE = 50
        shown = result.details[:_SAMPLE]
        console.print(
            f"\n[dim][verbose] first {len(shown)} updated ROMs "
            f"(of {result.roms_updated}):[/dim]"
        )
        for rom_name, keys in shown:
            console.print(f"[dim]  {rom_name:<30s}  {detail_verb}: {', '.join(keys)}[/dim]")
        if len(result.details) > _SAMPLE:
            console.print(f"[dim]  … {len(result.details) - _SAMPLE} more[/dim]")


def _print_generate_counts(result, verbose: bool, applied: bool) -> None:
    """The counts ``ledblinky generate`` and ``setup`` print after step 1."""
    console.print(
        f"  From SpinDoctor's library: [cyan]{result.controls_from_library}[/cyan] controls, "
        f"[cyan]{result.colors_from_library}[/cyan] colors"
    )
    console.print(
        f"  Synthesized: [cyan]{result.controls_synthesized}[/cyan] controls, "
        f"[cyan]{result.colors_synthesized}[/cyan] colors"
    )
    console.print(
        f"  Kept existing: [dim]{result.controls_existing_kept}[/dim] controls, "
        f"[dim]{result.colors_existing_kept}[/dim] colors"
    )
    if result.controls_replaced or result.colors_replaced:
        console.print(
            f"  [yellow]{'Replaced' if applied else 'Would replace'} existing[/yellow]: "
            f"[yellow]{result.controls_replaced}[/yellow] controls, "
            f"[yellow]{result.colors_replaced}[/yellow] colors, including any you changed yourself"
        )
    if result.skipped_no_input:
        console.print(
            f"  No data (not in the library, no -listxml input): "
            f"[yellow]{result.skipped_no_input}[/yellow]"
        )
    if verbose:
        for title, names in (("added", result.added), ("no data", result.no_data)):
            if names:
                shown = names[:50]
                more = f" … and {len(names) - len(shown)} more" if len(names) > len(shown) else ""
                console.print(f"[dim][verbose] {title}: {', '.join(shown)}{more}[/dim]")


@ledblinky_group.command("generate")
@_single_system_option("--system", "-s", default=None,
              help="Only this wheel's games (with --all-roms: this system's ROM folder; default MAME).")
@click.option("--all-roms", is_flag=True,
              help="Every ROM file in <roms_dir>\\<system> (and every entry in SpinDoctor's library), "
                   "not just the games in the wheels.")
@click.option("--overwrite", is_flag=True,
              help="Overwrite existing entries (default: keep community-maintained ones).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write to this directory instead of <ledblinky_dir>.")
@click.option("--verbose", is_flag=True, help="Print the files written and the ROMs added.")
def ledblinky_generate(system, all_roms, overwrite, apply_changes, output_dir, verbose):
    """Add the missing LEDBlinky controls.ini and Colors.ini entries.

    By default: the games in every wheel that uses MAME ROM names (MAME in
    the wheel's name, or MAME / HBMAME / Zinc as its default emulator), plus
    their parent ROMs, and only those with no entry yet. Existing entries
    are never changed. A missing entry comes from SpinDoctor's LEDBlinky
    library when it holds one (see `ledblinky prune`), exactly as it was,
    else is synthesized from `mame -listxml`.

    --all-roms covers every ROM file in the MAME folder instead, as before,
    plus every entry in the library, so it undoes `ledblinky prune`.
    LEDBlinky loads every entry when it starts, so tens of thousands of them
    delay its start.
    """
    config = _checked_cfg()

    if not config.mame_executable:
        err_console.print(
            "[red]mame_executable is not configured.[/red]  "
            "Run: spindoctor config set mame_executable /path/to/mame"
        )
        sys.exit(1)

    from .ledblinky import generate_for_roms

    warnings: list[str] = []
    names, _scope, listxml, label, empty = _ledblinky_targets(config, system, all_roms, warnings)
    for w in warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    if not names:
        console.print(empty)
        return
    console.print(f"Scope: {label}")

    out_path = Path(output_dir) if output_dir else None
    try:
        result = generate_for_roms(
            config,
            rom_names=names,
            output_dir=out_path,
            overwrite_existing=overwrite,
            dry_run=not apply_changes,
            listxml=listxml,
        )
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    for w in result.warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    changed = bool(result.added or (overwrite and (result.controls_synthesized or result.colors_synthesized)))
    if not changed and out_path is None:
        console.print("\n[green]Nothing missing[/green]: controls.ini and Colors.ini are left as they are.")
    else:
        label = "[green]wrote[/green]" if apply_changes else "[yellow]would write[/yellow]"
        console.print(f"\n{label} controls.ini → {result.controls_path}")
        console.print(f"{label} Colors.ini   → {result.colors_path}")
    _print_generate_counts(result, verbose, apply_changes)
    # Warn if Color-RGB.ini was missing (colors written in legacy format)
    has_legacy_warning = any("ledcolor=" in w or "P1_BUTTON1=" in w for w in result.warnings)
    if not has_legacy_warning and result.colors_synthesized:
        console.print(
            "[dim]  Colors.ini written in native P1_BUTTON1= format "
            "(Color-RGB.ini palette used for color name lookup)[/dim]"
        )
    if verbose:
        console.print(f"\n[dim][verbose] controls → {result.controls_path}[/dim]")
        console.print(f"[dim][verbose] colors   → {result.colors_path}[/dim]")
        if result.colors_synthesized:
            fmt = "legacy ledcolor=" if has_legacy_warning else "native P1_BUTTON1="
            console.print(f"[dim][verbose] colors format: {fmt}[/dim]")
    for b in result.backups:
        console.print(f"[dim]Backup: {b}[/dim]")
    if changed and not apply_changes:
        console.print("\n[yellow]Dry-run — pass [bold]--apply[/bold] to write.[/yellow]")


@ledblinky_group.command("setup")
@click.option("--all-roms", is_flag=True,
              help="Generate for every ROM file in <roms_dir>\\MAME (and every entry in SpinDoctor's "
                   "library), not just the games in the wheels.")
@click.option("--overwrite", is_flag=True,
              help="Overwrite existing entries (default: preserve community-maintained ones).")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True,
              help="Print per-ROM detail from each step.")
def ledblinky_setup(all_roms, overwrite, apply_changes, no_backup, verbose):
    """Run the full MAME LED setup in one step: generate + sync-players.

    Chains two operations in order:

    \b
      1. ledblinky generate [--all-roms] [--overwrite]
      2. ledblinky colors sync-players

    Equivalent to running those two commands in sequence with the same flags.
    Step 1 adds entries only for wheel games (and their parents) that have
    none; existing entries are preserved unless --overwrite is passed.
    Run after installing SpinDoctor, and again whenever you add MAME games
    to a wheel.

    \b
    Examples:
      spindoctor ledblinky setup                    :: preview
      spindoctor ledblinky setup --apply            :: commit both steps
      spindoctor ledblinky setup --apply --verbose
      spindoctor ledblinky setup --overwrite --apply
      spindoctor ledblinky setup --all-roms --apply :: every ROM file, as before
    """
    from . import ledblinky as lb

    config = _checked_cfg()

    if not config.mame_executable:
        err_console.print(
            "[red]mame_executable is not configured.[/red]  "
            "Run: spindoctor config set mame_executable /path/to/mame"
        )
        sys.exit(1)

    # ── 1/2: Generate ─────────────────────────────────────────────────────────
    console.rule("[bold blue]1/2  Generate (MAME)[/bold blue]")

    warnings: list[str] = []
    names, _scope, listxml, scope_label, empty = _ledblinky_targets(config, None, all_roms, warnings)
    for w in warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    if not names:
        console.print(empty)
        return
    console.print(f"Scope: {scope_label}")

    try:
        gen_result = lb.generate_for_roms(
            config,
            rom_names=names,
            output_dir=None,
            overwrite_existing=overwrite,
            dry_run=not apply_changes,
            listxml=listxml,
        )
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    for w in gen_result.warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    if gen_result.added or (overwrite and (gen_result.controls_synthesized or gen_result.colors_synthesized)):
        label = "[green]wrote[/green]" if apply_changes else "[yellow]would write[/yellow]"
        console.print(f"{label} controls.ini → {gen_result.controls_path}")
        console.print(f"{label} Colors.ini   → {gen_result.colors_path}")
    else:
        console.print("[green]Nothing missing[/green]: controls.ini and Colors.ini are left as they are.")
    _print_generate_counts(gen_result, verbose, apply_changes)
    if verbose:
        console.print(f"[dim][verbose] controls → {gen_result.controls_path}[/dim]")
        console.print(f"[dim][verbose] colors   → {gen_result.colors_path}[/dim]")
    for b in gen_result.backups:
        console.print(f"[dim]Backup of the file before this step: {b}[/dim]")

    # ── 2/2: Sync player colors ────────────────────────────────────────────────
    console.rule("[bold blue]2/2  Sync player colors[/bold blue]")

    try:
        sync_result = lb.sync_player_colors(
            config,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except (ValueError, FileNotFoundError) as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    _print_sync_player_counts(sync_result, verbose, "added")

    if not apply_changes:
        console.print(
            "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit both steps.[/yellow]"
        )
    elif sync_result.backup_path:
        console.print(f"\n[dim]Backup: {sync_result.backup_path}[/dim]")


@ledblinky_group.command("inspect-rom")
@click.argument("rom_name")
def ledblinky_inspect_rom(rom_name):
    """Diagnose why a ROM's LED colors may not be applying.

    Reads Colors.ini, controls.ini, LEDBlinkyControls.xml, and MAME listxml
    for the given ROM and reports what LEDBlinky would see — including
    mismatches, missing entries, and the path to LEDBlinky's own log file
    (written by LEDBlinky itself, not SpinDoctor).

    When output_dir is configured the full report is also saved there as
    ``<output_dir>/diagnostics/inspect-rom-<ROM>-<timestamp>.txt``.

    \b
    This is the first command to run when game colors are showing white or
    not changing from the default.

    \b
    Examples:
      spindoctor ledblinky inspect-rom 005
      spindoctor ledblinky inspect-rom 1942
    """
    from datetime import datetime as _dt

    from rich.text import Text

    from . import ledblinky as lb

    config = _cfg()
    data = lb.inspect_rom(config, rom_name)

    # Build the report as plain text so we can both print and optionally save it.
    lines: list[str] = []

    def _pr(text: str = "") -> None:
        """Print to console AND accumulate for the optional saved report."""
        lines.append(text)
        console.print(text)

    heading = escape(f"[{rom_name}]")
    _pr(f"\n[blue bold]LEDBlinky ROM Inspection — {heading}[/blue bold]")

    # Colors.ini
    _pr(f"\n[bold]Colors.ini[/bold]  {data['colors_ini_path']}")
    if data["colors_entry"]:
        _pr(f"  [green]✓ Found[/green] {heading} — {len(data['colors_entry'])} key(s):")
        for line in data["colors_entry"]:
            _pr(f"    [dim]{escape(line)}[/dim]")
    elif not data["ini_read"]:
        _pr("  [dim]No entry, and none is needed: LEDBlinky reads this file only for wheels with MAME "
            "in the name[/dim]")
    else:
        _pr("  [red]✗ NOT FOUND[/red] — LEDBlinky will use DEFAULT colors")

    # controls.ini
    _pr(f"\n[bold]controls.ini[/bold]  {data['controls_ini_path']}")
    if data["controls_entry"]:
        _pr(f"  [green]✓ Found[/green] {heading} — {len(data['controls_entry'])} key(s):")
        for line in data["controls_entry"]:
            _pr(f"    [dim]{escape(line)}[/dim]")
    elif not data["ini_read"]:
        _pr("  [dim]No entry, and none is needed[/dim]")
    else:
        _pr("  [yellow]⚠ NOT FOUND[/yellow] — LEDBlinky won't know which buttons this game uses")

    # LEDBlinkyControls.xml
    _pr(f"\n[bold]LEDBlinkyControls.xml[/bold]  {data['xml_path']}")
    if data["xml_emulators"]:
        _pr(f"  Emulators in XML: {escape(', '.join(data['xml_emulators']))}")
    if data["xml_rom_entries"]:
        _pr("  [green]✓ ROM entry found:[/green]")
        for entry in data["xml_rom_entries"]:
            _pr(f"    tag={entry['tag']}  emulator={escape(entry['emulator'])}")
            for k, v in entry["attrs"].items():
                _pr(f"      {k}={escape(v)}")
            for control, color in entry["colors"].items():
                _pr(f"      [dim]{control}: {escape(color)}[/dim]")
    else:
        _pr(
            f"  [yellow]⚠ No entry for {heading}[/yellow] — "
            f"LEDBlinky uses DEFAULT control group. "
            f"Colors.ini overrides may not apply."
        )

    # MAME listxml
    _pr("\n[bold]MAME listxml[/bold]")
    if data["listxml"]:
        lx = data["listxml"]
        _pr(f"  [green]✓ Found[/green] — {escape(lx['description'])}")
        _pr(f"    Players: {lx['players']}  Buttons: {lx['buttons']}  "
            f"Controls: {', '.join(lx['controls']) or 'none'}")
    else:
        _pr("  [dim]Not found in MAME listxml (MAME not configured or ROM not in DB)[/dim]")

    # LEDBlinky's own log (written by LEDBlinky, not SpinDoctor)
    _pr("\n[bold]LEDBlinky log[/bold]  (written by LEDBlinky itself — not SpinDoctor)")
    _pr(f"  Path: {data['log_path']}")
    if data["log_path"] and Path(str(data["log_path"])).exists():
        _pr(
            f"  [green]✓ Log exists[/green] — open it and search for {heading} "
            f"to see what name LEDBlinky received when the game last launched."
        )
    else:
        _pr(
            "  [yellow]⚠ Log not found[/yellow] — enable logging in LEDBlinky Settings "
            "to capture game-launch events and verify the ROM name being sent."
        )

    # Warnings / diagnostics
    if data["warnings"]:
        _pr("\n[bold]Diagnostics[/bold]")
        for w in data["warnings"]:
            if "NOT FOUND" in w or "NOT found" in w or "not found" in w:
                _pr(f"  [yellow]⚠[/yellow] {escape(w)}")
            elif "case" in w.lower():
                _pr(f"  [red]✗[/red] {escape(w)}")
            else:
                _pr(f"  [dim]·[/dim] {escape(w)}")

    # Summary guidance
    _pr("\n[bold]What to check next[/bold]")
    if not data["colors_entry"] and data["ini_read"]:
        _pr(
            "  1. Run [cyan]spindoctor ledblinky colors normalize --apply[/cyan] "
            "to ensure Colors.ini is in native format, then re-run generate+randomize."
        )
    if not data["xml_rom_entries"]:
        _pr(
            "  2. Open LEDBlinkyControls.xml and check the MAME emulator entry. "
            "If Colors.ini overrides are not applying, your version of LEDBlinky "
            "may require per-game XML entries, not just Colors.ini sections."
        )
    _pr(
        "  3. Open the LEDBlinky log and search for the game name to verify "
        "what name RocketLauncher sends to LEDBlinky at game launch. "
        + ("The name must exactly match the Colors.ini section header." if data["ini_read"] else
           "It must match the groupName above, where a space is an underscore.")
    )
    _pr(
        "  4. In LEDBlinky's main UI, check Settings → 'Use Color File' is enabled."
    )

    # Save report to output_dir if configured
    if getattr(config, "output_dir", ""):
        try:
            stamp = _dt.now().strftime("%Y%m%d_%H%M%S")
            out_dir = Path(config.output_dir) / "diagnostics"
            out_dir.mkdir(parents=True, exist_ok=True)
            report_path = out_dir / f"inspect-rom-{rom_name}-{stamp}.txt"
            plain = "\n".join(Text.from_markup(line).plain for line in lines)
            report_path.write_text(plain, encoding="utf-8")
            console.print(f"\n[dim]Report saved: {report_path}[/dim]")
        except OSError as exc:
            err_console.print(f"[yellow]Could not save report to output_dir: {exc}[/yellow]")


@ledblinky_group.command("audit")
@_single_system_option("--system", "-s", default=None,
              help="Only this wheel's games (with --all-roms: this system's ROM folder; default MAME).")
@click.option("--all-roms", is_flag=True,
              help="Audit every ROM file in <roms_dir>\\<system> (and every entry in SpinDoctor's "
                   "library) instead of the wheel games.")
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write a CSV report to this path.")
def ledblinky_audit(system, all_roms, report_csv):
    """Show LEDBlinky coverage of the wheel games: covered / can be added / no data.

    Checks every game in the wheels that use MAME ROM names (and their
    parent ROMs) against controls.ini and Colors.ini. A game that's missing
    can be added by `ledblinky generate` when SpinDoctor's LEDBlinky library
    holds its entry ("from-library") or MAME -listxml has its controls
    ("would-synth"). Also counts the live entries for games in no wheel,
    which `ledblinky prune` removes. Read-only.
    """
    config = _checked_cfg()

    from .ledblinky import audit_coverage
    from .ledblinky_library import Library, unused_entries

    warnings: list[str] = []
    names, scope, listxml, scope_label, empty = _ledblinky_targets(config, system, all_roms, warnings)
    for w in warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    if not names:
        console.print(empty)
        return

    library = Library()
    rows = audit_coverage(config, names, library=library, listxml=listxml, scope=scope)

    counts = {"covered": 0, "from-library": 0, "would-synth": 0, "no-input": 0, "missing": 0}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1

    summary = Table(title=f"LEDBlinky coverage — {scope_label}", box=box.ROUNDED)
    summary.add_column("Status", style="cyan")
    summary.add_column("Count", justify="right")
    summary.add_row("[green]Covered (controls.ini + Colors.ini)[/green]", str(counts["covered"]))
    summary.add_row("[yellow]Missing, in SpinDoctor's library[/yellow]", str(counts["from-library"]))
    summary.add_row("[yellow]Missing, would synthesize from -listxml[/yellow]", str(counts["would-synth"]))
    summary.add_row("[dim]No data: game has no input[/dim]", str(counts["no-input"]))
    summary.add_row("[red]No data: not in -listxml or the library[/red]", str(counts["missing"]))
    console.print(summary)

    missing_or_synth = [r for r in rows if r.status in ("from-library", "would-synth", "missing")]
    if missing_or_synth:
        tbl = Table(box=box.SIMPLE, show_header=True)
        tbl.add_column("ROM", style="cyan")
        if scope is not None:
            tbl.add_column("Wheels")
        tbl.add_column("In -listxml", justify="center")
        tbl.add_column("controls.ini", justify="center")
        tbl.add_column("Colors.ini", justify="center")
        tbl.add_column("Library", justify="center")
        tbl.add_column("Status")
        for r in missing_or_synth[:60]:
            cells = [r.rom_name]
            if scope is not None:
                cells.append(", ".join(r.wheels) or (f"parent of {r.parent_of}" if r.parent_of else ""))
            cells += [
                _status(r.in_listxml),
                _status(r.in_controls_ini),
                _status(r.in_colors_ini),
                _status(r.in_library),
                r.status,
            ]
            tbl.add_row(*cells)
        console.print(tbl)
        if len(missing_or_synth) > 60:
            console.print(f"  [dim]... and {len(missing_or_synth) - 60} more[/dim]")
    if counts["from-library"] or counts["would-synth"]:
        console.print("\nTo add them: [cyan]spindoctor ledblinky generate --apply[/cyan]")

    if scope is not None and scope.any_wheel:
        unused = unused_entries(config, scope)
        if unused.controls or unused.colors:
            console.print(
                f"\nThe live files also hold entries for games in no wheel: "
                f"[yellow]{unused.controls}[/yellow] of {unused.controls_total} in controls.ini, "
                f"[yellow]{unused.colors}[/yellow] of {unused.colors_total} in Colors.ini. "
                "LEDBlinky loads them all when it starts. "
                "[cyan]spindoctor ledblinky prune[/cyan] removes them (saved to SpinDoctor's library first)."
            )

    if report_csv:
        _write_ledblinky_audit_csv(rows, Path(report_csv))
        console.print(f"\n[dim]Report saved:[/dim] {report_csv}")


@ledblinky_group.command("prune")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit (default: dry-run preview).")
@click.option("--no-backup", is_flag=True,
              help="Skip the .bak backup of controls.ini / Colors.ini before writing.")
@click.option("--verbose", is_flag=True,
              help="List the entries removed (first 200 of each file).")
def ledblinky_prune(apply_changes, no_backup, verbose):
    """Remove controls.ini / Colors.ini entries for games in no wheel.

    LEDBlinky loads both files in full when it starts (LoadMameFilesAtStartup=1)
    and answers HyperSpin only after that, so an entry for every MAME ROM on
    disk delays its lights, and the ServoStik, by tens of seconds. Games in any
    wheel (hidden wheels included) and their parent ROMs keep their entries,
    untouched.

    Every removed entry is first saved to SpinDoctor's LEDBlinky library
    (~/.spindoctor/ledblinky_library), so nothing is lost:
    `ledblinky generate` puts an entry back, exactly as it was, when its game
    is added to a wheel, and `ledblinky generate --all-roms --apply` puts them
    all back. Dry-run by default.

    It stops, changing nothing, when a wheel or genre database is missing or
    can't be read. A Genre menu's built-in "All Games" entry needs no file,
    and a wheel folder with no game list of its own (a wheel with no games
    yet) counts as empty, with a warning, unless its games are MAME ROM names.
    """
    config = _checked_cfg()

    from .ledblinky_library import prune_entries

    try:
        result = prune_entries(config, dry_run=not apply_changes, backup=not no_backup)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    for w in result.warnings:
        console.print(f"[yellow]WARNING:[/yellow] {w}")
    console.print(f"Wheel databases read: {result.databases} (hidden wheels included)")
    for label, before, removed in (("controls.ini", result.controls_before, result.controls_removed),
                                   ("Colors.ini  ", result.colors_before, result.colors_removed)):
        console.print(
            f"  {label}: {before} entries, [yellow]{len(removed)}[/yellow] for games in no wheel, "
            f"[green]{before - len(removed)}[/green] kept"
        )
    if result.parents_kept:
        console.print(f"  [dim]{result.parents_kept} kept only as the parent of a wheel game[/dim]")
    if not (result.controls_removed or result.colors_removed):
        console.print("\n[green]Nothing to prune.[/green]")
        return
    mb = 1024 * 1024
    console.print(f"  Size: {result.bytes_before / mb:.1f} MB → {result.bytes_after / mb:.1f} MB")
    if verbose:
        for label, removed in (("controls.ini", result.controls_removed), ("Colors.ini", result.colors_removed)):
            shown = removed[:200]
            more = f" … and {len(removed) - len(shown)} more" if len(removed) > len(shown) else ""
            console.print(f"[dim][verbose] {label}: {', '.join(shown)}{more}[/dim]")
    if not apply_changes:
        console.print(
            f"\nRemoved entries would be saved to SpinDoctor's library first: {result.library_dir}"
        )
        console.print("[yellow]Dry-run — pass [bold]--apply[/bold] to prune.[/yellow]")
        return
    console.print(f"\n[green]Pruned.[/green] Removed entries saved to {result.library_dir}")
    if result.community_saved:
        console.print(f"[dim]Community controls file copied to {result.community_saved}[/dim]")
    for b in result.backups:
        console.print(f"[dim]Backup: {b}[/dim]")
    console.print(
        "Put an entry back with [cyan]spindoctor ledblinky generate --apply[/cyan] once its game is "
        "in a wheel, or all of them with [cyan]--all-roms[/cyan]."
    )


# ─── report ───────────────────────────────────────────────────────────────────

@cli.command("report")
@_system_options
@click.option("--format", "fmt", default="summary",
              type=click.Choice(["table", "csv", "summary"]))
@click.option("--output", "-o", type=click.Path(dir_okay=False), default=None,
              help="Write the report to this path instead of stdout.")
@click.option("--no-media", is_flag=True,
              help="Skip media checks (faster on large libraries).")
@click.option("--no-fuzzy", is_flag=True, help="Skip fuzzy ROM/DB matching.")
def report(system, all_systems, fmt, output, no_media, no_fuzzy):
    """Generate a read-only audit report without making any changes."""
    config = _checked_cfg()
    systems = _resolve_systems(config, system, all_systems)

    from .audit import RomPathIndex, audit_system

    all_results: list[SystemAuditResult] = []
    rom_index = RomPathIndex(config)
    with _make_progress(bar=False) as prog:
        task = prog.add_task("Scanning…", total=len(systems))
        for sys_name in systems:
            prog.update(task, description=f"Scanning [cyan]{sys_name}[/cyan]…")
            all_results.append(
                audit_system(sys_name, config,
                             check_media_flag=not no_media,
                             fuzzy=not no_fuzzy,
                             rom_index=rom_index)
            )
            prog.advance(task)

    if fmt == "csv":
        if not output:
            err_console.print("[red]--output is required for CSV format.[/red]")
            sys.exit(1)
        _write_audit_csv(all_results, Path(output))
        console.print(f"[green]Report written:[/green] {output}")
        return

    if fmt == "summary":
        tbl = Table(title="Audit Summary", box=box.ROUNDED)
        tbl.add_column("System", style="cyan")
        tbl.add_column("ROMs", justify="right")
        tbl.add_column("DB", justify="right")
        tbl.add_column("Match", justify="right", style="green")
        tbl.add_column("Fuzzy", justify="right", style="blue")
        tbl.add_column("ROM only", justify="right", style="yellow")
        tbl.add_column("DB only", justify="right", style="red")
        tbl.add_column("No meta", justify="right", style="magenta")
        tbl.add_column("No media", justify="right", style="magenta")
        tbl.add_column("Ignored", justify="right", style="dim")
        for r in all_results:
            tbl.add_row(
                r.system_name,
                str(r.total_roms), str(r.total_db_entries),
                str(r.roms_in_db), str(len(r.fuzzy_matches)),
                str(r.roms_not_in_db), str(r.db_entries_no_rom),
                str(len(r.missing_metadata_entries)),
                str(len(r.missing_media_entries)) if r.media_checked else "—",
                str(r.ignored_count),
            )
        console.print(tbl)
        if output:
            with _open_report(output) as f:
                from rich.console import Console as RC
                RC(file=f, no_color=True, soft_wrap=True).print(tbl)
            console.print(f"[green]Report written:[/green] {output}")
        return

    for r in all_results:
        _print_audit_result(r, show_matched=False)
    if output:
        _write_audit_csv(all_results, Path(output))
        console.print(f"[green]Report written:[/green] {output}")


# ─── preview ──────────────────────────────────────────────────────────────────

@cli.command("preview")
@_single_system_option("--system", "-s", default=None,
              help="System to render (use --all to do every system).")
@click.option("--all", "all_systems", is_flag=True,
              help="One subfolder per system inside --output-dir.")
@click.option("--output-dir", "-o", type=click.Path(), required=True,
              help="Where to write the index.html / cards / index.png.")
@click.option("--format", "fmt", default="html",
              type=click.Choice(["html", "png", "both"]),
              help="Contact-sheet output format. PNG requires Pillow.")
@click.option("--columns", default=6, type=int,
              help="Contact-sheet column count (default 6).")
@click.option("--include-missing", is_flag=True,
              help="Show games with no wheel as a placeholder cell.")
@click.option("--game", "single_game", default=None,
              help="Render only this game's card (no contact sheet).")
@click.option("--open", "open_in_browser", is_flag=True,
              help="Open the index in the default browser when done.")
@click.option("--media-dir", "media_dir", type=click.Path(exists=True, file_okay=False),
              default=None,
              help="Read media from this folder instead of HyperSpin's Media, e.g. a "
                   "fetch-media --output-dir folder, to look at a batch before it goes in.")
def preview_cmd(system, all_systems, output_dir, fmt, columns,
                include_missing, single_game, open_in_browser, media_dir):
    """Generate visual previews of a system's wheels / themes / media.

    \b
    Two output modes:
      • Contact sheet — grid of every wheel (HTML or PNG).
      • Per-game card — full-page mock of a HyperSpin entry (HTML).

    \b
    Examples:
      spindoctor preview --system MAME --output-dir D:\\Preview
      spindoctor preview --all --output-dir D:\\Preview --format both
      spindoctor preview --system NES --output-dir D:\\Out --game "Super Mario Bros"
      spindoctor preview --system NES --output-dir D:\\Out --open
      spindoctor preview --system NES --media-dir D:\\Staged --output-dir D:\\Out
    """
    import webbrowser

    from .preview import (
        collect_previews,
        collect_previews_including_missing,
        render_game_card_html,
        render_system_overview,
        render_systems_index_html,
        pillow_available,
        resolve_media_base,
    )

    config = _checked_cfg()
    media_base = resolve_media_base(Path(media_dir)) if media_dir else None

    if fmt in ("png", "both") and not pillow_available():
        console.print(
            "[yellow]Pillow not installed — PNG output will fall back to HTML. "
            "Install with: pip install -e .[preview][/yellow]"
        )

    if single_game and (all_systems or not system):
        err_console.print(
            "[red]--game requires --system NAME (one system at a time).[/red]"
        )
        sys.exit(1)

    out_base = Path(output_dir)
    systems = _resolve_systems(config, system, all_systems, with_main_menu=True)

    formats: tuple[str, ...]
    if fmt == "html":
        formats = ("html",)
    elif fmt == "png":
        formats = ("png",)
    else:
        formats = ("html", "png")

    primary_index: Optional[Path] = None
    pages: list[tuple[str, int, Path]] = []

    for sys_name in systems:
        items = (
            collect_previews_including_missing(sys_name, config, media_base)
            if include_missing
            else collect_previews(sys_name, config, media_base)
        )

        if single_game:
            match = next((i for i in items if i.game_name == single_game), None)
            if match is None:
                # Try display-name match.
                match = next(
                    (i for i in items if i.display_name == single_game), None,
                )
            if match is None:
                err_console.print(
                    f"[red]No game named '{single_game}' in {sys_name}.[/red]"
                )
                sys.exit(1)
            target = out_base / f"{single_game}.html"
            render_game_card_html(match, target)
            console.print(f"[green]Wrote card:[/green] {target}")
            primary_index = target
            continue

        sys_dir = out_base / sys_name if all_systems else out_base
        if not items:
            console.print(
                f"[yellow]{sys_name}: no games with media to preview.[/yellow]"
            )
            continue

        result = render_system_overview(
            sys_name, items, sys_dir,
            columns=columns,
            include_missing=include_missing,
            formats=formats,
        )
        console.print(
            f"[green]{sys_name}:[/green] {len(result['cards'])} card(s) · "
            f"index: {result['index_html']}"
            + (f" · png: {result['index_png']}" if result['index_png'] else "")
        )
        pages.append((sys_name, len(items), result["index_html"]))
        primary_index = result["index_html"]

    if len(pages) > 1:
        primary_index = render_systems_index_html(pages, out_base / "all-systems.html")
        console.print(f"[green]All systems:[/green] {escape(str(primary_index))}")

    if open_in_browser and primary_index is not None:
        # The preview is written either way; a browser that can't start
        # (none installed, blocked, broken) is a warning, not a crash.
        try:
            shown = webbrowser.open(primary_index.resolve().as_uri())
        except (OSError, webbrowser.Error) as exc:
            shown = False
            err_console.print(f"[yellow]Couldn't open a browser: {escape(str(exc))}[/yellow]")
        if not shown:
            err_console.print(f"[yellow]Open the preview yourself: {escape(str(primary_index))}[/yellow]")


# ─── ledblinky: HyperSpin Search compatibility (check / fix) ──────────────────

@ledblinky_group.command("check")
@click.option("--menus", default="Search",
              help="Comma-separated special menus to check. Default: Search.")
def ledblinky_check(menus):
    """Find LedBlinky process hooks in HyperSpin's menu settings, and wheel sections it can't reach.

    \b
    Looks in <hyperspin_dir>\\Menu\\<MenuName>\\Settings.ini for
    Start_Hyperspin_Process / Exit_Hyperspin_Process lines that start or stop
    LEDBlinky.exe when the menu opens or closes. LedBlinky never looks these
    menus up in LEDBlinkyControls.xml; that file is checked for <emulator>
    sections no wheel reaches: LedBlinky cuts a wheel name at its last dot
    (Tiger Game.com -> Tiger_Game), so a Tiger_Game.com section is never used.
    """
    from . import ledblinky as lb

    config = _cfg()
    menu_list = [m.strip() for m in menus.split(",") if m.strip()]
    result = lb.scan(config, menus=menu_list)

    tbl = Table(title="LedBlinky compatibility scan", box=box.ROUNDED)
    tbl.add_column("Check", style="cyan")
    tbl.add_column("Result")

    tbl.add_row(
        "ledblinky_dir",
        f"{_status(result['ledblinky_dir_exists'])} "
        f"{config.ledblinky_dir or '[dim]<not set>[/dim]'}",
    )
    tbl.add_row(
        "LEDBlinkyControls.xml",
        f"{_status(result['controls_xml_exists'])} "
        f"{result['controls_xml_path'] or '[dim]—[/dim]'}",
    )
    if result["controls_xml_exists"]:
        unreachable = result.get("unreachable_sections") or []
        tbl.add_row(
            "Wheel sections",
            f"[red]{len(unreachable)} never used[/red]: "
            + ", ".join(s["emuname"] for s in unreachable)
            if unreachable else "[green]none unreachable[/green]",
        )

    for info in result["menu_inis"]:
        hooks = info["has_hooks"]
        tbl.add_row(
            f"{info['menu']} menu INI",
            f"exists={_status(info['exists'])}  "
            f"hooks={'[red]yes[/red]' if hooks else '[green]no[/green]'}",
        )

    if result["global_settings_ini"]:
        tbl.add_row(
            "HyperSpin Settings.ini hooks",
            "[dim]present (expected — left untouched)[/dim]"
            if result["global_settings_has_hooks"]
            else "[dim]absent[/dim]",
        )

    console.print(tbl)

    if result["ok"]:
        console.print("[green]✓ No issues detected.[/green]")
        return

    console.print("\n[yellow bold]Issues:[/yellow bold]")
    for issue in result["issues"]:
        console.print(f"  • {issue}")
    hooked = [info["menu"] for info in result["menu_inis"] if info["has_hooks"]]
    if hooked:
        console.print(
            f"\nRun [cyan]spindoctor ledblinky fix --menus {','.join(hooked)}[/cyan] "
            "to preview the patch (re-run with [cyan]--apply[/cyan] to commit)."
        )


@ledblinky_group.command("fix")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the patch (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write patched files here instead of in-place.")
@click.option("--no-backup", is_flag=True,
              help="Skip .bak backups when writing in-place.")
@click.option("--menus", default="Search",
              help="Comma-separated special menus to patch. Default: Search. "
                   "Other options: Genre, Favorites.")
def ledblinky_fix(apply_changes, output_dir, no_backup, menus):
    """Comment out LEDBlinky process hooks in HyperSpin's Search / Genre / Favorites menu settings.

    \b
    In each requested menu's <hyperspin_dir>\\Menu\\<MenuName>\\Settings.ini,
    comments out the Start_Hyperspin_Process / Exit_Hyperspin_Process lines
    that start or stop LEDBlinky.exe when the menu opens or closes. If the
    Settings.ini does not exist, there are no hooks to remove — this is not
    an error.

    \b
    LEDBlinkyControls.xml is not touched: LedBlinky reads its <emulator> and
    <frontEnd> sections and never looks these menus up there. Older versions
    of this command added <game name="Search" ... spindoctor="compat-stub" />
    entries to it; LedBlinky ignores them, so they can stay.

    \b
    Writes in-place to hyperspin_dir (not to output_dir).
    Use --output-dir only when you want to preview the patched files without
    touching your live cabinet install.

    \b
    Examples:
      spindoctor ledblinky fix                              :: preview (default)
      spindoctor ledblinky fix --apply                      :: commit in-place
      spindoctor ledblinky fix --apply --menus Search,Genre,Favorites
      spindoctor ledblinky fix --apply --output-dir D:\\Output  :: write to D:\\Output (test)
    """
    from . import ledblinky as lb

    config = _checked_cfg()
    # ledblinky fix is an in-place patcher — do NOT fall back to config.output_dir.
    # Only use an explicit --output-dir when one is passed on the command line.
    out_base = Path(output_dir) if output_dir else None
    menu_list = [m.strip() for m in menus.split(",") if m.strip()]

    _print_dry_run(apply_changes)

    result = lb.apply_fix(
        config,
        output_base=out_base,
        dry_run=not apply_changes,
        backup=not no_backup,
        menus=menu_list,
    )

    # Show config paths used so the user can verify they point to the right places.
    console.print(f"\n[dim]ledblinky_dir : {config.ledblinky_dir or '[not set]'}[/dim]")
    console.print(f"[dim]hyperspin_dir : {config.hyperspin_dir or '[not set]'}[/dim]")

    console.print("\n[blue bold]HyperSpin per-menu INIs[/blue bold]")
    console.print(
        "[dim]  (path: <hyperspin_dir>\\Menu\\<MenuName>\\Settings.ini — "
        "comments out LEDBlinky process hooks that start or stop LEDBlinky.exe "
        "when the menu opens or closes)[/dim]"
    )
    tbl = Table(box=box.SIMPLE, show_header=True)
    tbl.add_column("Menu", style="cyan")
    tbl.add_column("Path")
    tbl.add_column("Hook lines", justify="right")
    tbl.add_column("Status")
    for info in result["menu_inis"]:
        if info.get("error"):
            # "not found" is non-fatal — it just means HyperSpin has never written
            # LEDBlinky hooks into that menu's Settings.ini, so there's nothing to remove.
            err_text = info["error"]
            if "not found" in err_text:
                status = "[dim]✓ no Settings.ini → no hooks to remove[/dim]"
            else:
                status = f"[yellow]{err_text}[/yellow]"
            tbl.add_row(info["menu"], str(info["src"]), "—", status)
            continue
        if info["lines_changed"] == 0:
            status = "[green]✓ no hooks found[/green]"
        elif apply_changes and info["wrote"]:
            status = "[green]patched[/green]"
        else:
            status = "[yellow]would patch[/yellow]"
        tbl.add_row(
            info["menu"],
            str(info["path"]),
            str(info["lines_changed"]),
            status,
        )
    console.print(tbl)

    if result["errors"]:
        console.print("\n[red]Errors:[/red]")
        for e in result["errors"]:
            console.print(f"  • {e}")
        _mark_failed()

    if apply_changes and result["backup"]:
        console.print(
            "\n[dim]Backups saved as <file>.YYYYMMDD_HHMMSS.bak next to each modified file.[/dim]"
        )


@ledblinky_group.command("patch-settings")
@click.option(
    "--fe-lwa", default=None,
    help="LWA animation filename for the frontend active state (FELWAFile in "
         "[FEOptions]).  E.g. 'Slow Fade.lwa'.  Pass empty string to stop "
         "all animation and show static colors.  Omit to leave unchanged.",
)
@click.option(
    "--ss-lwa", default=None,
    help="LWA animation filename for the screen saver (FEScreenSaverLWAFile in "
         "[FEOptions]).  E.g. 'Slow Fade.lwa'.  Pass empty string to silence "
         "the screen saver animation.  Omit to leave unchanged.",
)
@click.option(
    "--game-lwa", default=None,
    help="LWA animation filename for in-game unassigned buttons "
         "(GamePlayLWAFile in [GameOptions]).  Pass empty string to turn off "
         "random flashing on unused buttons during gameplay, which is also "
         "what the command does with none of these three options.  Omit to "
         "leave unchanged.",
)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the patch (default: dry-run preview).")
@click.option("--no-backup", is_flag=True,
              help="Skip the .bak backup when writing in-place.")
@click.option("--verbose", is_flag=True, help="Print the settings file path being patched.")
def ledblinky_patch_settings(fe_lwa, ss_lwa, game_lwa, apply_changes, no_backup, verbose):
    """Patch Settings.ini to fix animations and silence unused buttons.

    \b
    Patches keys in Settings.ini:

      GamePlayLWAFile (in [GameOptions])
        Animation on unassigned buttons DURING gameplay. Pass "" to make unused
        buttons go dark instead of flashing (done for you when no option is given).

      FELWAFile (in [FEOptions])
        Animation while actively browsing HyperSpin (omit to leave unchanged).
        Pass a .lwa filename for a smooth fade, or "" for static colors.

      FEScreenSaverLWAFile (in [FEOptions])
        Animation played during the HyperSpin screen saver (omit to leave unchanged).
        Pass a .lwa filename or "" to silence.

    Only the settings you name are written. A file has to be in LEDBlinky's lwa
    folder; <Random> and LEDBlinky's other <...> values work too.

    \b
    Examples:
      spindoctor ledblinky patch-settings               # preview only
      spindoctor ledblinky patch-settings --apply       # fix in-game flash
      spindoctor ledblinky patch-settings --fe-lwa "Slow Fade.lwa" --apply
      spindoctor ledblinky patch-settings --fe-lwa "" --apply  # static FE
      spindoctor ledblinky patch-settings --ss-lwa "Slow Fade.lwa" --apply
      spindoctor ledblinky patch-settings --fe-lwa "Slow Fade.lwa" --ss-lwa "Slow Fade.lwa" --apply
    """
    from . import ledblinky as lb

    config = _checked_cfg()
    if fe_lwa is None and ss_lwa is None and game_lwa is None:
        game_lwa = ""

    _print_dry_run(apply_changes)

    try:
        result = lb.patch_ledblinky_settings(
            config,
            fe_lwa_file=fe_lwa,
            ss_lwa_file=ss_lwa,
            game_play_lwa_file=game_lwa,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1) from exc

    console.print(f"\n[blue bold]Settings.ini[/blue bold]  {result.settings_path}")

    if not result.changes and not result.missing:
        console.print(
            "  [green]✓ No changes needed — already at the requested values.[/green]"
        )
    if result.changes:
        verb = (
            "[yellow]would change[/yellow]"
            if result.dry_run
            else "[green]changed[/green]"
        )
        for change in result.changes:
            console.print(f"  {verb}: {change}")

        if verbose:
            console.print(f"\n[dim][verbose] Settings.ini: {result.settings_path}[/dim]")
            console.print(f"[dim][verbose] keys patched ({len(result.changes)}):[/dim]")
            for change in result.changes:
                console.print(f"[dim]  {change}[/dim]")

        if not result.dry_run and result.backup_path:
            console.print(f"\n[dim]Backup saved: {result.backup_path}[/dim]")
    for key in result.missing:
        console.print(f"  [red]Not changed: {key} isn't in this file.[/red] Set it once in "
                      "LEDBlinky's own settings program, then try again.")

    # Hint: list available .lwa files
    lwa_files = lb.list_lwa_files(config)
    if lwa_files:
        sample = ", ".join(lwa_files[:8])
        ellipsis_ = " …" if len(lwa_files) > 8 else ""
        console.print(
            f"\n[dim]Available .lwa files ({len(lwa_files)} found): "
            f"{sample}{ellipsis_}[/dim]"
        )
    elif config.ledblinky_dir:
        console.print(
            "[dim]No .lwa files found in ledblinky_dir — "
            "check that the directory is correct.[/dim]"
        )
    if result.missing:
        raise SystemExit(1)


@ledblinky_group.group("colors")
def ledblinky_colors_group():
    """Manage named color definitions in Color-RGB.ini.

    \b
    Subcommands:
      list          Show all color definitions
      add           Add a brand-new named color to Color-RGB.ini
      edit          Rename / recolor an existing color and propagate the change
      normalize     Convert hex-format Colors.ini entries to named P1_BUTTON format
      brightness    Rescale every color to a uniform brightness percentage
      randomize     Randomly reassign palette colors to game button sections
      unify         One color for every lit button of a wheel, game or the cabinet
      sync-players  Mirror P1 colors to P2+ based on controls.ini button layout
    """


@ledblinky_colors_group.command("list")
def ledblinky_colors_list():
    """List all named color definitions from Color-RGB.ini.

    Shows the name, native R/G/B intensity values (0-48 range as stored in
    the file), and the equivalent #RRGGBB hex code for reference.
    """
    from pathlib import Path as _Path
    from . import ledblinky as lb

    config = _checked_cfg()

    path = _Path(config.ledblinky_dir) / lb.COLOR_RGB_NAME
    if not path.exists():
        console.print(f"[red]{lb.COLOR_RGB_NAME} not found at {path}[/red]")
        raise SystemExit(1)

    _, entries = lb.parse_color_rgb_ini(path)

    tbl = Table(box=box.SIMPLE, show_header=True)
    tbl.add_column("Name", style="cyan", no_wrap=True)
    tbl.add_column("R (0-48)", justify="right")
    tbl.add_column("G (0-48)", justify="right")
    tbl.add_column("B (0-48)", justify="right")
    tbl.add_column("Hex (#RRGGBB)")
    for e in entries:
        tbl.add_row(escape(e.name), str(e.r), str(e.g), str(e.b), e.to_hex())

    console.print(tbl)
    console.print(f"\n[dim]{len(entries)} color definitions in {path}[/dim]")


@ledblinky_colors_group.command("edit")
@click.argument("color_name")
@click.option("--name", "new_name", default=None,
              help="New name for the color (omit to keep the existing name).")
@click.option(
    "--hex", "hex_color", default=None,
    help="New color as a RRGGBB hex string (e.g. 06BEE1). "
         "Converted from 0-255 per channel to the 0-48 intensity range for storage. "
         "Mutually exclusive with --rgb.",
)
@click.option(
    "--rgb", "rgb_values", default=None,
    help="New R,G,B values in the native 0-48 intensity range (e.g. 0,38,42). "
         "Mutually exclusive with --hex.",
)
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit changes to disk (default: dry-run preview).")
@click.option("--no-backup", is_flag=True,
              help="Skip .bak backups when writing in-place.")
def ledblinky_colors_edit(color_name, new_name, hex_color, rgb_values, apply_changes, no_backup):
    """Edit a color definition and propagate the rename to all LEDBlinky files.

    \b
    COLOR_NAME  current name in Color-RGB.ini (e.g. 'Blue').

    At least one of --name, --hex, or --rgb must be supplied.
    Run with just the color name to inspect its current definition.

    \b
    Three files are updated:
      1. Color-RGB.ini          — name and/or R,G,B values
      2. Colors.ini             — every value that equals COLOR_NAME exactly
      3. LEDBlinkyControls.xml  — every  color="COLOR_NAME"  attribute

    \b
    Examples:
      spindoctor ledblinky colors edit Blue              :: inspect current Blue
      spindoctor ledblinky colors edit Blue --name Turquoise --hex 06BEE1 --apply
      spindoctor ledblinky colors edit Red --rgb 48,0,12 --apply
      spindoctor ledblinky colors edit Orange --name Amber --apply
    """
    from pathlib import Path as _Path
    from . import ledblinky as lb

    config = _checked_cfg()

    # ── Inspect-only (no options given) ──────────────────────────────────────
    if new_name is None and hex_color is None and rgb_values is None:
        path = _Path(config.ledblinky_dir) / lb.COLOR_RGB_NAME
        if not path.exists():
            console.print(f"[red]{lb.COLOR_RGB_NAME} not found at {path}[/red]")
            raise SystemExit(1)
        _, entries = lb.parse_color_rgb_ini(path)
        for e in entries:
            if e.name == color_name:
                console.print(
                    f"[cyan]{escape(e.name)}[/cyan]  "
                    f"R={e.r}  G={e.g}  B={e.b}  ({e.to_hex()})"
                )
                return
        console.print(f"[red]Color '{escape(color_name)}' not found in {lb.COLOR_RGB_NAME}.[/red]")
        raise SystemExit(1)

    # ── Mutual exclusion ─────────────────────────────────────────────────────
    if hex_color and rgb_values:
        console.print("[red]Error: --hex and --rgb are mutually exclusive.[/red]")
        raise SystemExit(1)

    # ── Parse new RGB values ──────────────────────────────────────────────────
    new_r = new_g = new_b = None

    if hex_color:
        try:
            tmp = lb.ColorEntry.from_hex("_", hex_color)
            new_r, new_g, new_b = tmp.r, tmp.g, tmp.b
        except ValueError as exc:
            console.print(f"[red]Error:[/red] {escape(str(exc))}")
            raise SystemExit(1) from exc

    elif rgb_values:
        parts = [p.strip() for p in rgb_values.split(",")]
        if len(parts) != 3:
            console.print(
                "[red]Error: --rgb requires three comma-separated integers "
                "in the 0-48 range, e.g. 0,0,48.[/red]"
            )
            raise SystemExit(1)
        try:
            new_r, new_g, new_b = int(parts[0]), int(parts[1]), int(parts[2])
            if not all(0 <= v <= 48 for v in (new_r, new_g, new_b)):
                raise ValueError("all values must be in the range 0-48")
        except ValueError as exc:
            console.print(f"[red]Error: --rgb {exc}[/red]")
            raise SystemExit(1) from exc

    resolved_name = new_name if new_name is not None else color_name

    _print_dry_run(apply_changes)

    try:
        result = lb.apply_color_rename(
            config,
            old_name=color_name,
            new_name=resolved_name,
            new_r=new_r,
            new_g=new_g,
            new_b=new_b,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1) from exc

    # ── Report ────────────────────────────────────────────────────────────────
    verb = "would update" if result.dry_run else "updated"
    console.print(f"\n[blue bold]Color-RGB.ini[/blue bold]  {result.color_rgb_path}")

    if result.new_name != color_name:
        console.print(
            f"  Name: [yellow]{escape(color_name)}[/yellow] → [green]{escape(result.new_name)}[/green]"
        )
    if new_r is not None:
        preview = lb.ColorEntry("_", new_r, new_g, new_b).to_hex()
        console.print(f"  RGB: R={new_r}, G={new_g}, B={new_b}  ({preview})")

    console.print(
        "\n  Colors.ini: "
        + (f"[green]{result.colors_ini_replacements}[/green]"
           if result.colors_ini_replacements
           else "[dim]0[/dim]")
        + f" reference(s) {verb}"
    )
    console.print(
        "  LEDBlinkyControls.xml: "
        + (f"[green]{result.controls_xml_replacements}[/green]"
           if result.controls_xml_replacements
           else "[dim]0[/dim]")
        + f" attribute(s) {verb}"
    )

    if not result.dry_run and result.backup_paths:
        console.print(
            "\n[dim]Backups: "
            + ", ".join(str(p) for p in result.backup_paths)
            + "[/dim]"
        )


@ledblinky_colors_group.command("add")
@click.argument("name")
@click.option("--hex", "hex_color", default=None,
              help="Color as a RRGGBB hex string (e.g. 06BEE1), converted from "
                   "0-255 per channel to the 0-48 range. Mutually exclusive with --rgb.")
@click.option("--rgb", "rgb_values", default=None,
              help="Native R,G,B values in the 0-48 intensity range (e.g. 0,38,42). "
                   "Mutually exclusive with --hex.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the change to disk (default: dry-run preview).")
@click.option("--no-backup", is_flag=True,
              help="Skip the .bak backup before writing.")
def ledblinky_colors_add(name, hex_color, rgb_values, apply_changes, no_backup):
    """Add a brand-new named color to Color-RGB.ini.

    \b
    NAME  the new color's name (must be unique, e.g. 'Turquoise').

    Give the color with either --hex or --rgb. The new name becomes available
    everywhere colors are picked (admin buttons, fill-defaults, animations, ...).
    To change an existing color instead, use 'ledblinky colors edit'.

    \b
    spindoctor ledblinky colors add Turquoise --hex 06BEE1 --apply
    spindoctor ledblinky colors add "Hot Pink" --rgb 48,8,28 --apply
    """
    from . import ledblinky as lb

    config = _checked_cfg()

    if hex_color and rgb_values:
        console.print("[red]Error: --hex and --rgb are mutually exclusive.[/red]")
        raise SystemExit(1)
    if not hex_color and not rgb_values:
        console.print("[red]Error: give the color with --hex RRGGBB or --rgb R,G,B.[/red]")
        raise SystemExit(1)

    if hex_color:
        try:
            tmp = lb.ColorEntry.from_hex("_", hex_color)
            r, g, b = tmp.r, tmp.g, tmp.b
        except ValueError as exc:
            console.print(f"[red]Error:[/red] {escape(str(exc))}")
            raise SystemExit(1) from exc
    else:
        parts = [p.strip() for p in rgb_values.split(",")]
        if len(parts) != 3:
            console.print("[red]Error: --rgb requires three comma-separated integers "
                          "in the 0-48 range, e.g. 0,38,42.[/red]")
            raise SystemExit(1)
        try:
            r, g, b = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            console.print("[red]Error: --rgb values must be integers, e.g. 0,38,42.[/red]")
            raise SystemExit(1)

    _print_dry_run(apply_changes)
    try:
        result = lb.add_color(config, name, r, g, b,
                              dry_run=not apply_changes, backup=not no_backup)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1) from exc

    verb = "would add" if result.dry_run else "added"
    preview = lb.ColorEntry("_", result.r, result.g, result.b).to_hex()
    console.print(f"\n[blue bold]Color-RGB.ini[/blue bold]  {result.color_rgb_path}")
    console.print(f"  {verb}: [green]{result.name}[/green] = "
                  f"R={result.r}, G={result.g}, B={result.b}  ({preview})")
    if result.dry_run:
        console.print("\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]")
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")


@ledblinky_colors_group.command("normalize")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True,
              help="Print each section converted and the key mapping applied.")
def ledblinky_colors_normalize(apply_changes, no_backup, verbose):
    """Convert hex-format Colors.ini entries to named P1_BUTTON format.

    SpinDoctor-generated Colors.ini entries use bare hex values::

    \b
        [powerins]
        ledcolor1=FF0000      →  P1_BUTTON1=Red
        ledcolor2=FFFF00      →  P1_BUTTON2=Yellow
        joystick=FFFFFF       →  P1_JOYSTICK=White
        start=FFFFFF          →  P1_START=White
        coin=FF8000           →  P1_COIN=Orange

    The nearest match from Color-RGB.ini is chosen for each hex value.
    Sections already in named format are left completely untouched.
    Run normalize before colors edit so renames propagate to every section.
    Run normalize before colors randomize so all sections are reachable.

    \b
    Examples:
      spindoctor ledblinky colors normalize              :: preview changes
      spindoctor ledblinky colors normalize --apply      :: commit changes
      spindoctor ledblinky colors normalize --apply --verbose  :: show per-section detail
    """
    from . import ledblinky as lb

    config = _cfg()
    try:
        result = lb.normalize_colors_ini(
            config,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    verb = "would convert" if result.dry_run else "converted"
    console.print(
        f"\n[blue bold]Colors.ini[/blue bold]  {result.colors_ini_path}"
    )

    if result.keys_converted == 0:
        console.print(
            "\n[dim]Nothing to normalize — all sections already use named format.[/dim]"
        )
    else:
        console.print(
            f"  {verb}: "
            f"[green]{result.sections_converted}[/green] section(s), "
            f"[green]{result.keys_converted}[/green] key(s)"
        )
        if result.dry_run:
            console.print(
                "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
            )
        elif result.backup_path:
            console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")

    if verbose and result.converted_details:
        _VERBOSE_SAMPLE = 50
        shown = result.converted_details[:_VERBOSE_SAMPLE]
        console.print(
            f"\n[dim][verbose] first {len(shown)} converted sections "
            f"(of {result.sections_converted}):[/dim]"
        )
        for sec_name, key_changes in shown:
            console.print(f"[dim]  [{sec_name}][/dim]")
            for old_k, new_k, color in key_changes:
                console.print(f"[dim]    {old_k} → {new_k}={color}[/dim]")
        if len(result.converted_details) > _VERBOSE_SAMPLE:
            console.print(
                f"[dim]  … {len(result.converted_details) - _VERBOSE_SAMPLE} more sections[/dim]"
            )


@ledblinky_colors_group.command("brightness")
@click.option("--scale", "scale_pct", required=True, type=float,
              metavar="PCT",
              help="Target brightness level (0–100).  "
                   "100 = your own colors, as they were before SpinDoctor dimmed them. "
                   "50 = half brightness.  10 = near-dark night mode.  0 = all off.")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True, help="Print the Color-RGB.ini path and color count scaled.")
def ledblinky_colors_brightness(scale_pct, apply_changes, no_backup, verbose):
    """Set the brightness of every Color-RGB.ini color.

    Each color is set to PCT percent of its original, so shades such as Gray
    and DarkRed stay shades.  SpinDoctor keeps the originals in
    spindoctor-brightness.json beside Color-RGB.ini: any level can follow any
    other, and 100 gives back exactly the colors you had.  A color you edit
    while the palette is dimmed keeps its new value as its original.

    \b
    Examples:
      spindoctor ledblinky colors brightness --scale 100 --apply   :: your own colors
      spindoctor ledblinky colors brightness --scale 50  --apply   :: half brightness
      spindoctor ledblinky colors brightness --scale 10  --apply   :: night mode
      spindoctor ledblinky colors brightness --scale 75           :: preview 75%
    """
    from . import ledblinky as lb

    if not (0.0 <= scale_pct <= 100.0):
        console.print("[red]Error:[/red] --scale must be between 0 and 100.")
        raise SystemExit(1)

    config = _cfg()
    try:
        result = lb.scale_colors_brightness(
            config,
            scale_pct=scale_pct,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    verb = "would scale" if result.dry_run else "scaled"
    console.print(
        f"\n[blue bold]Color-RGB.ini[/blue bold]  {result.color_rgb_path}"
    )
    console.print(
        f"  {verb}: [green]{result.colors_scaled}[/green] color(s) "
        f"at [cyan]{scale_pct:.0f}%[/cyan] brightness"
    )
    if result.first_time:
        console.print(
            "  [dim]The colors in the file now count as 100%. If an older SpinDoctor dimmed them, first put "
            "back a copy of Color-RGB.ini from before that.[/dim]"
        )
    if result.dry_run:
        console.print(
            "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
        )
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")
    if verbose:
        console.print(f"\n[dim][verbose] Color-RGB.ini: {result.color_rgb_path}[/dim]")
        if result.color_changes:
            console.print(f"[dim][verbose] per-color changes at {scale_pct:.0f}%:[/dim]")
            for name, or_, og, ob, nr, ng, nb in result.color_changes:
                old_hex = f"#{round(or_/48*255):02X}{round(og/48*255):02X}{round(ob/48*255):02X}"
                new_hex = f"#{round(nr/48*255):02X}{round(ng/48*255):02X}{round(nb/48*255):02X}"
                changed = "→" if (or_, og, ob) != (nr, ng, nb) else "="
                console.print(
                    f"[dim]  {escape(f'{name:<20s}')}  {or_:2d},{og:2d},{ob:2d} ({old_hex})  "
                    f"{changed}  {nr:2d},{ng:2d},{nb:2d} ({new_hex})[/dim]"
                )


@ledblinky_colors_group.command("randomize")
@click.option("--seed", type=int, default=None,
              help="Integer seed for reproducible output.  "
                   "Omit for a fresh random shuffle every run.")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True,
              help="Print the Colors.ini path, palette size, and sections updated.")
def ledblinky_colors_randomize(seed, apply_changes, no_backup, verbose):
    """Give each game its own random button colors.

    For every section in Colors.ini that has lit player buttons:

    \b
      - P*_BUTTON* and P*_JOYSTICK keys: each color the game uses now becomes
        one random color, a different one for each.  Buttons that match keep
        matching (for all players), and a layout with several colors keeps
        several.
      - P*_COIN and P*_START keys get random colors of their own.
      - Each game gets its own independent draw — the cabinet looks varied.
      - Only EXISTING keys are updated.  New button lines are never added, and
        a button that is dark on purpose (Black, 0,0,0) stays dark.
      - Black / off colors are excluded from the pool.

    \b
    Examples:
      spindoctor ledblinky colors randomize               :: preview
      spindoctor ledblinky colors randomize --apply       :: commit
      spindoctor ledblinky colors randomize --seed 42 --apply  :: reproducible
    """
    from . import ledblinky as lb

    config = _cfg()
    try:
        result = lb.randomize_entry_colors(
            config,
            dry_run=not apply_changes,
            backup=not no_backup,
            seed=seed,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    verb = "would update" if result.dry_run else "updated"
    console.print(
        f"\n[blue bold]Colors.ini[/blue bold]  {result.colors_ini_path}"
    )
    console.print(
        f"  Palette size   : [cyan]{result.palette_size}[/cyan] non-black colors"
    )
    console.print(
        f"  Sections {verb:13s}: [green]{result.sections_updated}[/green]"
    )
    if result.wheels:
        console.print(f"  Wheels           : {escape(', '.join(f'{s} ({n})' for s, n in result.wheels.items()))}")
    if result.sections_skipped_old_format:
        console.print(
            f"  [yellow]Sections skipped (old format): "
            f"{result.sections_skipped_old_format}[/yellow]"
        )
        console.print(
            "  [yellow]→ These use ledcolor1=/joystick=/start=/coin= hex keys.[/yellow]"
        )
        console.print(
            "  [yellow]→ Run [bold]spindoctor ledblinky colors normalize --apply[/bold] "
            "first, then re-run randomize.[/yellow]"
        )
    if result.sections_skipped:
        console.print(
            f"  Sections skipped (empty)  : [dim]{result.sections_skipped}[/dim] "
            f"(no lit buttons or ledcolor keys — left unchanged)"
        )
    if result.kept_dark:
        console.print(f"  Left dark on purpose      : [dim]{result.kept_dark}[/dim] button(s)")
    if result.seed is not None:
        console.print(f"  Seed             : [dim]{result.seed}[/dim]")
    if result.dry_run and result.sections_updated:
        console.print(
            "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
        )
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")
    if verbose:
        console.print(f"\n[dim][verbose] Colors.ini: {result.colors_ini_path}[/dim]")
        console.print(
            f"[dim][verbose] palette={result.palette_size} colors  "
            f"updated={result.sections_updated}  "
            f"skipped_old_fmt={result.sections_skipped_old_format}  "
            f"skipped_empty={result.sections_skipped}[/dim]"
        )
        if result.updated_details:
            _VERBOSE_SAMPLE = 50
            shown = result.updated_details[:_VERBOSE_SAMPLE]
            console.print(
                f"[dim][verbose] first {len(shown)} updated sections "
                f"(of {result.sections_updated}):[/dim]"
            )
            for sec_name, btn_color, cs_color in shown:
                console.print(
                    f"[dim]  {sec_name:<30s}  buttons={escape(str(btn_color))}  "
                    f"coin/start={escape(str(cs_color))}[/dim]"
                )
            if len(result.updated_details) > _VERBOSE_SAMPLE:
                console.print(
                    f"[dim]  … {len(result.updated_details) - _VERBOSE_SAMPLE} more[/dim]"
                )


@ledblinky_colors_group.command("unify")
@click.option("--color", "color", required=True, metavar="COLOR",
              help="A Color-RGB.ini color name (see 'ledblinky colors list').")
@_single_system_option("--system", "-s", default=None, metavar="WHEEL",
                       help="Only this wheel, named as the Main Menu shows it "
                            "(default: every wheel).")
@click.option("--game", "games", multiple=True, metavar="GAME",
              help="Only this game, named as the wheel's database lists it. "
                   "Repeat for more games. Needs --system.")
@click.option("--keep-admin", is_flag=True,
              help="Leave the in-game Exit / Pause / Select colors as they are.")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True,
              help="List every color replaced and how many buttons had it.")
def ledblinky_colors_unify(color, system, games, keep_admin, apply_changes, no_backup, verbose):
    """Light every lit button of a wheel or game in one color.

    Every button that lights for the games in scope gets COLOR, in
    LEDBlinkyControls.xml (consoles and other wheels, and the in-game
    Exit / Pause / Select buttons) and in Colors.ini (MAME ROMs).

    \b
      - Only colors change: no button is lit or darkened. Which keys a
        game's buttons use, and which buttons light, stay as they are.
      - Buttons that are dark on purpose (Black, 0,0,0) stay dark.
      - --game: a game with no group of its own gets a copy of its wheel's
        DEFAULT group first, so the rest of the wheel keeps its colors.
        Not on MAME wheels, where a game's group lists the buttons it
        lights: there only its Colors.ini section (and a group it already
        has) changes.
      - Colors.ini is keyed by ROM: a ROM on two MAME wheels changes on both.

    \b
    Examples:
      spindoctor ledblinky colors unify --color Blue -s "Super Nintendo Entertainment System"
      spindoctor ledblinky colors unify --color Blue -s "Super Nintendo Entertainment System" --apply
      spindoctor ledblinky colors unify --color Red -s MAME --game pacman --apply
      spindoctor ledblinky colors unify --color White --keep-admin --apply   :: every wheel
    """
    from . import ledblinky as lb

    config = _cfg()
    try:
        result = lb.unify_colors(
            config, color, system=system, games=list(games), keep_admin=keep_admin,
            dry_run=not apply_changes, backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    if result.games:
        scope = f"{', '.join(result.games)} on {result.system}"
    else:
        scope = result.system or "every wheel"
    verb = "would change" if result.dry_run else "changed"
    console.print(f"\n[blue bold]One color[/blue bold]  [cyan]{escape(result.color)}[/cyan] for {escape(scope)}"
                  + ("  (Exit / Pause / Select kept)" if result.keep_admin else ""))
    if result.controls_xml_path is not None:
        console.print(f"\n[bold]LEDBlinkyControls.xml[/bold]  {result.controls_xml_path}")
        if result.system and result.emulator is None:
            console.print(f"  [yellow]No section for {escape(result.system)} — nothing to change "
                          "there.[/yellow]")
        else:
            if result.emulator:
                console.print(f"  Section        : [cyan]{escape(result.emulator)}[/cyan]")
            if result.xml_groups_added:
                console.print(f"  New game groups: [green]{result.xml_groups_added}[/green] "
                              "(copied from the wheel's DEFAULT)")
            if result.games_without_group:
                console.print(f"  [dim]No group of their own (MAME: Colors.ini only): "
                              f"{escape(', '.join(result.games_without_group))}[/dim]")
            console.print(f"  Buttons {verb:12s}: [green]{result.xml_controls_changed}[/green] "
                          f"in [green]{result.xml_groups_changed}[/green] group(s)")
    if result.colors_ini_path is not None:
        console.print(f"\n[bold]Colors.ini[/bold]  {result.colors_ini_path}")
        console.print(f"  Keys {verb:15s}: [green]{result.ini_keys_changed}[/green] "
                      f"in [green]{result.ini_sections_changed}[/green] section(s)")
        if result.ini_sections_old_format:
            console.print(f"  [yellow]Old hex-format sections left as they are: "
                          f"{result.ini_sections_old_format} (run 'ledblinky colors "
                          "normalize' first).[/yellow]")
    elif result.system and result.wheel_games is None:
        console.print(f"\n[dim]Colors.ini: no readable database for {escape(result.system)}, "
                      "so no ROM sections to change.[/dim]")
    if result.wheels_changed:
        console.print(f"\nGames {verb}: [green]{result.games_changed}[/green] on "
                      f"[green]{result.wheels_changed}[/green] wheel(s)")
    if result.own_color_games and not result.games:
        console.print(f"\nGames with colors of their own: [yellow]{result.own_color_games}[/yellow] "
                      f"({'would be replaced' if result.dry_run else 'replaced'})")
    if result.kept_dark:
        console.print(f"\n[dim]Left dark on purpose: {result.kept_dark} button(s).[/dim]")
    if verbose and result.replaced:
        console.print("\n[dim]Colors replaced:[/dim]")
        for old, n in sorted(result.replaced.items(), key=lambda kv: (-kv[1], kv[0])):
            console.print(f"[dim]  {escape(f'{old:<20s}')} {n}[/dim]")

    if not (result.changes or result.already or result.ini_sections_old_format):
        if result.kept_dark:
            console.print("\n[dim]Nothing to change: every button there is dark on purpose.[/dim]")
        else:
            first = "setup" if result.system and lb.is_mame_named(result.system) else "profiles"
            console.print(f"\n[yellow]Nothing to change: no lights are set up yet for {escape(scope)}.[/yellow] "
                          f"Run `spindoctor ledblinky {first}` to set them up.")
    elif not result.changes:
        console.print("\n[dim]Nothing to change — already all "
                      f"{escape(result.color)}.[/dim]")
    elif result.dry_run:
        console.print("\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit. "
                      "Restart LEDBlinky to see it.[/yellow]")
    else:
        for path in (result.xml_backup_path, result.ini_backup_path):
            if path:
                console.print(f"[dim]Backup: {path}[/dim]")
        console.print("\n[green]Done.[/green] Restart LEDBlinky to see it.")


@ledblinky_colors_group.command("sync-players")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--override", is_flag=True,
              help="Replace existing P2+ color entries with the current P1-mirrored "
                   "color. Without this flag, existing entries are never changed.")
@click.option("--verbose", is_flag=True,
              help="Print every key added (or replaced) per ROM.")
def ledblinky_colors_sync_players(apply_changes, no_backup, override, verbose):
    """Mirror P1 colors to all additional players based on controls.ini.

    ``ledblinky generate`` writes Colors.ini sections with P1 keys only.
    When a game has multiple players (P2, P3, P4, …), those buttons have no
    color entry and fall back to the XML default color instead of the per-game
    palette you configured.

    This command closes that gap: for every ROM that has both a Colors.ini
    section and a controls.ini entry, it adds any missing P{n}_KEY entries
    (where n >= 2) by mirroring the matching P1 color.  Works for any number
    of additional players — P2, P3, P4, and beyond.

    \b
    Rules:
      - Only adds keys that are listed in controls.ini (no invented buttons).
      - Only mirrors from P1 — if P1_KEY is absent, that key is skipped.
      - Never overwrites existing Colors.ini keys unless --override is passed.
      - ROMs with no controls.ini entry are left unchanged.
      - P1 keys are never modified regardless of --override.

    \b
    Examples:
      spindoctor ledblinky colors sync-players                       :: preview
      spindoctor ledblinky colors sync-players --apply               :: commit
      spindoctor ledblinky colors sync-players --apply --verbose
      spindoctor ledblinky colors sync-players --apply --override    :: replace existing P2+ entries
    """
    from . import ledblinky as lb

    config = _cfg()
    try:
        result = lb.sync_player_colors(
            config,
            dry_run=not apply_changes,
            backup=not no_backup,
            override=override,
        )
    except (ValueError, FileNotFoundError) as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    console.print(
        f"\n[blue bold]Colors.ini[/blue bold]  {result.colors_ini_path}"
    )
    _print_sync_player_counts(result, verbose, "added/replaced")

    if result.dry_run and result.roms_updated:
        console.print(
            "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
        )
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")


@ledblinky_group.command("profiles")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", "-v", is_flag=True,
              help="List unresolved games and every warning.")
def ledblinky_profiles(apply_changes, no_backup, verbose):
    """Give every game a profile that lights only the buttons it can use.

    Reads the keymap each wheel really launches with (RocketLauncher
    Emulators.ini / Games.ini -> emulator folder -> that emulator's key
    config) and writes LEDBlinky profiles whose keys match it.

    \b
      - Consoles: each system's DEFAULT lights the pad's buttons as the
        emulator maps them (RetroArch, DeSmuME, melonDS, SSF, PokeMini, MESS,
        Flycast, PPSSPP, DuckStation, PCSX2 2.x, Vita3K, EKA2L1, Cxbx-R,
        WinUAE, BigPEmu, SNESGT, Project64's N-Rage, Mugen); MESS consoles
        also light their keypad, keyboard, Start and Select keys.
      - Wheels whose emulator keys can't be read (PC game launchers, Flash
        players) light the keys each game's AHK keymapper profile remaps.
      - Arcade wheels LEDBlinky doesn't treat as MAME (CPS, Neo Geo, CAVE,
        ST-V, Zinc, gun and driving wheels…) get one profile per game.
      - Existing Naomi / Model 2 / Model 3 / Type X profiles are re-keyed
        (Naomi and Atomiswave on Demul or Flycast).
      - HBMAME / PacMAME / MAME ROMs missing from Controls.ini borrow their
        parent's entry; the community controls.dat button count is used
        where it disagrees with MAME's.
      - Favorites / Most Played / Recently Played copy each game's source
        profile.
      - A wheel's section is named as LEDBlinky looks it up, cut at the last
        dot (Nokia_N-Gage_2 for Nokia N-Gage 2.0); one under the whole name
        is renamed, its groups kept.
      - Colors and Exit / Pause lights you changed for one game stay, and so
        do an arcade game's voices. On an arcade wheel, a game's own
        Colors.ini entry sets its colors.

    \b
    Examples:
      spindoctor ledblinky profiles              :: preview
      spindoctor ledblinky profiles --apply      :: write (with .bak backups)
    """
    from . import ledblinky_profiles as lp

    config = _cfg()
    try:
        builder = lp.plan_profiles(config)
        result = builder.write(dry_run=not apply_changes, backup=not no_backup)
    except (ValueError, OSError) as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("System")
    table.add_column("Action")
    table.add_column("Groups", justify="right")
    table.add_column("Keymap / note", style="dim")
    for a in result.actions:
        note = "; ".join(x for x in (a.source, a.note) if x)
        table.add_row(a.system, a.action, str(a.groups), note)
    console.print(table)
    console.print(
        f"\nProfiles: [green]{result.groups_written}[/green]   "
        f"Controls.ini entries added: [green]{len(result.controls_ini_added)}[/green]   "
        f"community button counts: [green]{len(result.controls_ini_community)}[/green]   "
        f"unresolved games: [yellow]{len(result.unresolved_roms)}[/yellow]"
    )
    for key, systems in sorted(result.unroutable_keys.items()):
        console.print(
            f"[yellow]Note:[/yellow] {key} has no LED in LEDBlinkyInputMap.xml "
            f"(used by {', '.join(sorted(systems))})."
        )
    if verbose:
        for system, rom in result.unresolved_roms:
            console.print(f"[dim]  unresolved  {system}: {rom}[/dim]")
        for w in result.warnings:
            console.print(f"[dim]  {w}[/dim]")
    elif result.unresolved_roms or result.warnings:
        console.print("[dim]Pass --verbose to list unresolved games and warnings.[/dim]")
    verb = "Would write" if result.dry_run else "Wrote"
    for p in result.written:
        console.print(f"{verb} {p}")
    for b in result.backups:
        console.print(f"[dim]Backup: {b}[/dim]")
    if result.dry_run and result.written:
        console.print("\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]")


def _sync_ledblinky_collection(config, target_system: str, apply_changes: bool) -> None:
    """Refresh LEDBlinky profiles for a rebuilt collection wheel (best effort)."""
    from ._wheels import refresh_ledblinky_profiles
    outcome = refresh_ledblinky_profiles(config, target_system, dry_run=not apply_changes)
    if outcome is None:
        return
    ok, message = outcome
    console.print(escape(message) if ok else f"[yellow]WARNING:[/yellow] {escape(message)}")


@ledblinky_group.command("fill-defaults")
@click.option("--color", "default_color", default="White", show_default=True,
              help="Named color from Color-RGB.ini for player buttons. "
                   "Must exist in Color-RGB.ini.")
@click.option("--buttons", "n_buttons", default=6, show_default=True, type=int,
              help="Number of P{n}_BUTTON entries per player (clamped 1-8).")
@click.option("--players", "n_players", default=1, show_default=True,
              type=click.IntRange(1, 4),
              help="Number of player blocks to generate (P1–P4).  "
                   "All players get the same color (mirrored).")
@click.option("--admin-buttons", "admin_buttons", default=0, show_default=True,
              type=int,
              help="Extra admin/cabinet buttons to add on the next player slot "
                   "(P{players+1}).  0 disables the admin block.")
@click.option("--admin-color", "admin_color", default="White", show_default=True,
              help="Named color for the admin button block.")
@click.option("--override-uniform", is_flag=True,
              help="Also update existing sections where ALL button colors are "
                   "the same value, including games you made one color yourself: "
                   "the preview says how many have another color now.  "
                   "Mixed-color sections are never touched.")
@click.option("--no-add-keys", is_flag=True,
              help="When overriding, only replace values of keys already "
                   "present — do not insert new P*_BUTTON/JOYSTICK/START/COIN "
                   "keys.  Only meaningful with --override-uniform.")
@_single_system_option("--system", default=None, metavar="SYSTEM",
              help="Process only this HyperSpin system.  Default: all systems "
                   "(including Favorites / Recently Played / Most Played).")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True, help="Print the Colors.ini path and add/override/skip counts.")
def ledblinky_fill_defaults(
    default_color, n_buttons, n_players, admin_buttons, admin_color,
    override_uniform, no_add_keys, system, apply_changes, no_backup, verbose,
):
    """Add default Colors.ini entries for ROMs with no LED mapping.

    When a MAME ROM has no entry in Colors.ini, LedBlinky treats all of its
    buttons as inactive and turns them off (black).  Use this command to append
    a uniform default entry for every ROM that is not already covered, so
    unmapped buttons glow a steady color instead of going dark.

    LEDBlinky reads Colors.ini only for wheels with MAME in the name.  For a
    console or any other wheel, run `ledblinky profiles` to set up the lights.

    Run `ledblinky setup` first: it gives MAME games their real buttons and
    colors, but skips games that are in Colors.ini already.

    With --players 2 --buttons 8 each generated entry looks like::

    \b
        [rom_name]
        P1_BUTTON1=White  ...  P1_BUTTON8=White
        P1_JOYSTICK=White  P1_START=White  P1_COIN=White
        P2_BUTTON1=White  ...  P2_BUTTON8=White
        P2_JOYSTICK=White  P2_START=White  P2_COIN=White

    Add --admin-buttons 6 --admin-color Green for cabinet-level buttons::

    \b
        P3_BUTTON1=Green  ...  P3_BUTTON6=Green
        P3_COIN=Green  P3_START=Green

    By default only ROMs with no existing section are touched.  Pass
    --override-uniform to also update existing entries where all button colors
    are identical (e.g. all White), replacing them with the new --color.
    Sections with mixed colors (e.g. one Red button, one Blue button) are
    never modified regardless of flags.

    Use --no-add-keys with --override-uniform to preserve the exact set of
    keys already in the section — only the color VALUES are replaced, and no
    new P*_BUTTON entries are inserted.

    Synthetic wheels (Favorites, Recently Played, Most Played) are included
    so games that appear only in those wheels are also covered.

    \b
    Examples:
      spindoctor ledblinky fill-defaults                              :: preview
      spindoctor ledblinky fill-defaults --apply                      :: commit
      spindoctor ledblinky fill-defaults --players 2 --buttons 8 --apply
      spindoctor ledblinky fill-defaults --players 2 --admin-buttons 6 --admin-color Green --apply
      spindoctor ledblinky fill-defaults --system "MAME"              :: one system
      spindoctor ledblinky fill-defaults --color Purple --apply
      spindoctor ledblinky fill-defaults --color White --override-uniform --apply
      spindoctor ledblinky fill-defaults --color White --override-uniform --no-add-keys --apply
    """
    from . import ledblinky as lb

    config = _cfg()
    try:
        result = lb.fill_default_colors(
            config,
            default_color=default_color,
            n_buttons=n_buttons,
            n_players=n_players,
            admin_buttons=admin_buttons,
            admin_color=admin_color,
            override_uniform=override_uniform,
            no_add_keys=no_add_keys,
            system=system,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    verb_add = "would add" if result.dry_run else "added"
    verb_ovr = "would update" if result.dry_run else "updated"
    console.print(
        f"\n[blue bold]Colors.ini[/blue bold]  {result.colors_ini_path}"
    )
    console.print(
        f"  ROMs checked   : [cyan]{result.roms_checked}[/cyan]"
    )

    players_desc = (
        f"players=[cyan]{n_players}[/cyan], " if n_players > 1 else ""
    )
    admin_desc = (
        f", admin=[cyan]{admin_buttons}×{escape(admin_color)}[/cyan]"
        if admin_buttons > 0 else ""
    )
    color_desc = (
        f"({players_desc}color=[cyan]{escape(default_color)}[/cyan], "
        f"buttons=[cyan]{n_buttons}[/cyan]{admin_desc})"
    )

    if result.roms_added:
        console.print(
            f"  {verb_add:12s} : [green]{result.roms_added}[/green] "
            f"new entr{'y' if result.roms_added == 1 else 'ies'} {color_desc}"
        )
    if result.roms_overridden:
        no_keys_note = " (no new keys)" if no_add_keys else ""
        console.print(
            f"  {verb_ovr:12s} : [green]{result.roms_overridden}[/green] "
            f"uniform entr{'y' if result.roms_overridden == 1 else 'ies'} "
            f"→ [cyan]{escape(default_color)}[/cyan]{no_keys_note}"
        )
        if result.colors_lost:
            console.print(
                f"  colors lost    : [yellow]{sum(result.overridden_colors.values())}[/yellow] "
                f"of them had another color: {escape(result.colors_lost)}"
            )
    if result.roms_skipped_mixed:
        console.print(
            f"  skipped mixed  : [yellow]{result.roms_skipped_mixed}[/yellow] "
            f"entr{'y' if result.roms_skipped_mixed == 1 else 'ies'} "
            f"(mixed colors — not overridden)"
        )
    if result.roms_checked == 0:
        console.print("\n[yellow]Nothing to change: no games were found in the wheel databases.[/yellow]")
    elif result.roms_added == 0 and result.roms_overridden == 0:
        console.print(
            "\n[dim]Nothing to change — every ROM already has a Colors.ini entry.[/dim]"
        )
        if override_uniform and result.roms_skipped_mixed:
            console.print(
                "[dim]  (some entries have mixed colors and were intentionally skipped)[/dim]"
            )
    if result.dry_run and result.roms_added_mame:
        console.print(
            f"\n[yellow]{result.roms_added_mame} of the new entries are for MAME games.[/yellow] If you haven't run "
            "`spindoctor ledblinky setup --apply` since you added them, do that first: it gives them their real "
            "buttons and colors, but skips games that are in Colors.ini already."
        )
    if system and not lb.is_mame_named(system):
        console.print(
            "\n[yellow]LEDBlinky reads Colors.ini only for wheels with MAME in the name[/yellow], so its entries "
            f"alone light nothing on {escape(system)}. Run `spindoctor ledblinky profiles` to set up its lights."
        )
    elif result.roms_not_mame:
        console.print(
            f"\n[yellow]{result.roms_not_mame} of the entries are for games on wheels without MAME in the "
            "name.[/yellow] LEDBlinky doesn't read Colors.ini for those wheels, so they light nothing by "
            "themselves. Run `spindoctor ledblinky profiles` to set up their lights."
        )

    if result.dry_run and (result.roms_added or result.roms_overridden):
        console.print(
            "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
        )
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")
    if verbose:
        console.print(f"\n[dim][verbose] Colors.ini: {result.colors_ini_path}[/dim]")
        if result.added_rom_names:
            console.print(f"[dim][verbose] added ({len(result.added_rom_names)}):[/dim]")
            for name in result.added_rom_names:
                console.print(f"[dim]  + {name}[/dim]")
        if result.overridden_rom_names:
            console.print(f"[dim][verbose] overridden ({len(result.overridden_rom_names)}):[/dim]")
            for name in result.overridden_rom_names:
                console.print(f"[dim]  ~ {name}[/dim]")
        if result.roms_skipped_mixed:
            console.print(
                f"[dim][verbose] skipped mixed: {result.roms_skipped_mixed} "
                f"(hand-crafted entries left untouched)[/dim]"
            )


# ─── ledblinky admin-buttons ──────────────────────────────────────────────────

@ledblinky_group.group("admin-buttons")
def ledblinky_admin_buttons_group():
    """Manage cabinet-level (admin) button colors across all Colors.ini entries.

    \b
    Subcommands:
      set   Write per-button admin colors to every ROM section in Colors.ini

    NOTE: this writes ``P{n}_BUTTON`` keys to Colors.ini. On cabinets whose
    admin buttons are the MAME UI controls (UI_CANCEL/UI_PAUSE/UI_SELECT), the
    in-game admin lights are driven by ``LEDBlinkyControls.xml`` instead — use
    ``ledblinky admin-leds`` for those. Run ``admin-leds`` (no options) to see
    which mechanism your cabinet uses.
    """


@ledblinky_admin_buttons_group.command("set")
@click.option("--player", "admin_player", default=3, show_default=True,
              type=click.IntRange(1, 6),
              help="Player slot for the admin/cabinet buttons "
                   "(P1–P6).  Use P{players+1} of your cabinet — e.g. 3 "
                   "for a 2-player cabinet.")
@click.option("--colors", "colors_csv", default=None, metavar="C1,C2,...",
              help="Comma-separated list of color names, one per button "
                   "(e.g. 'Red,Blue,Green,White,White,Yellow').  "
                   "Determines how many button keys are written.  "
                   "Use --colors OR --color+--count, not both.")
@click.option("--color", "uniform_color", default=None, metavar="COLOR",
              help="Single color applied to all admin buttons (combine with --count).")
@click.option("--count", "button_count", default=6, show_default=True, type=int,
              help="Number of buttons when using --color (ignored with --colors).")
@_apply_backup_options(_LB_APPLY_HELP, _LB_BACKUP_HELP)
@click.option("--verbose", is_flag=True, help="Print the Colors.ini path and sections updated.")
def ledblinky_admin_buttons_set(
    admin_player, colors_csv, uniform_color, button_count, apply_changes, no_backup, verbose,
):
    """Set individual admin/cabinet button colors across ALL Colors.ini sections.

    This command walks every ROM section in ``Colors.ini`` and writes
    (or overwrites) the ``P{player}_BUTTON*`` keys for the admin/cabinet
    player slot so that those buttons always display the specified colors
    regardless of which game is currently running.

    \b
    Color list form — one color per button:
      spindoctor ledblinky admin-buttons set \\
          --colors "Red,Blue,Green,White,White,Yellow" --apply

    \b
    Uniform form — same color on every button:
      spindoctor ledblinky admin-buttons set --color Green --count 6 --apply

    \b
    Specify player slot explicitly (default is 3 for a 2-player cabinet):
      spindoctor ledblinky admin-buttons set --player 3 \\
          --colors "Red,Blue,Green,White,White,Yellow" --apply

    \b
    Dry-run preview (default — no files written):
      spindoctor ledblinky admin-buttons set --colors "Red,Blue,Green,White,White,Yellow"
    """
    from . import ledblinky as lb

    # Resolve button_colors list
    if colors_csv and uniform_color:
        console.print(
            "[red]Error:[/red] Use --colors OR --color+--count, not both."
        )
        raise SystemExit(1)
    if colors_csv:
        button_colors = [c.strip() for c in colors_csv.split(",") if c.strip()]
        if not button_colors:
            console.print("[red]Error:[/red] --colors list is empty.")
            raise SystemExit(1)
    elif uniform_color:
        button_count = max(1, button_count)
        button_colors = [uniform_color] * button_count
    else:
        console.print(
            "[red]Error:[/red] Provide --colors 'C1,C2,...' or --color COLOR [--count N]."
        )
        raise SystemExit(1)

    config = _cfg()
    _print_dry_run(apply_changes)
    try:
        result = lb.patch_admin_button_colors(
            config,
            button_colors=button_colors,
            admin_player=admin_player,
            dry_run=not apply_changes,
            backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    colors_display = ", ".join(
        f"[cyan]{escape(c)}[/cyan]" for c in result.button_colors
    )
    verb = "would update" if result.dry_run else "updated"
    console.print(
        f"\n[blue bold]Colors.ini[/blue bold]  {result.colors_ini_path}"
    )
    console.print(
        f"  Admin slot   : [cyan]P{result.admin_player}[/cyan]"
    )
    console.print(
        f"  Button colors: {colors_display}"
    )
    if result.sections_updated == 0:
        console.print(
            "\n[dim]Nothing to update — all sections already have these colors.[/dim]"
        )
    else:
        console.print(
            f"  {verb}      : [green]{result.sections_updated}[/green] "
            f"section{'s' if result.sections_updated != 1 else ''}"
        )
        if result.dry_run:
            console.print(
                "\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]"
            )
        elif result.backup_path:
            console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")
    if verbose:
        console.print(f"\n[dim][verbose] Colors.ini: {result.colors_ini_path}[/dim]")
        if result.updated_section_names:
            console.print(
                f"[dim][verbose] sections updated ({len(result.updated_section_names)}, "
                f"player=P{result.admin_player}):[/dim]"
            )
            for name in result.updated_section_names:
                console.print(f"[dim]  ~ {name}[/dim]")
        else:
            console.print(f"[dim][verbose] no sections updated (player=P{result.admin_player})[/dim]")


@ledblinky_group.group("admin-leds", invoke_without_command=True)
@click.pass_context
def ledblinky_admin_leds_group(ctx):
    """Manage the admin LED buttons that stay lit *during gameplay*.

    These are the always-active MAME UI controls in LEDBlinkyControls.xml —
    Exit (UI_CANCEL), Pause (UI_PAUSE), Select (UI_SELECT) — lit regardless of
    game input. (Separate from ``admin-buttons set``, which writes Colors.ini
    P{n}_BUTTON keys that don't drive in-game admin lighting on UI-control
    cabinets.)

    \b
    Subcommands:
      show       Print the current in-game admin LED state (default)
      set        Uniform colors on all games (e.g. --select off, --exit Red)
      randomize  Random color per control group (per-game variety)
      add        Add the admin controls to games/consoles that lack them
      remove     Remove the admin controls (those buttons go dark in-game)

    Run with no subcommand to show the current state.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(ledblinky_admin_leds_show)


def _print_admin_led_result(result, scope_label):
    """Shared summary printer for the mutating admin-leds subcommands."""
    console.print(f"\n[blue bold]LEDBlinkyControls.xml[/blue bold]  {result.controls_xml_path}")
    console.print(f"  Scope: [cyan]{escape(scope_label)}[/cyan]")
    for friendly, summary in result.requested.items():
        console.print(f"  [cyan]{friendly}[/cyan] → {escape(summary)}")
    verb = "would change" if result.dry_run else "changed"
    kc = getattr(result, "keycode_changes", 0)
    parts = [f"[green]{result.active_changes}[/green] alwaysActive",
             f"[green]{result.color_changes}[/green] color"]
    # --search-on / --lmouse-on add a key and the -off ones remove one; name each.
    for count, what in ((getattr(result, "keycodes_added", 0), "added"),
                        (getattr(result, "keycodes_removed", 0), "removed")):
        if count:
            parts.append(f"[green]{count}[/green] key(s) {what}")
    console.print(
        f"  {verb}: [green]{result.groups_changed}[/green] control group(s) "
        f"({' + '.join(parts)})"
    )
    if (result.groups_changed == 0 and result.active_changes == 0
            and result.color_changes == 0 and kc == 0):
        console.print("\n[dim]Nothing to change — already in the requested state.[/dim]")
    elif result.dry_run:
        console.print("\n[yellow]Dry-run — pass [bold]--apply[/bold] to commit.[/yellow]")
    elif result.backup_path:
        console.print(f"\n[dim]Backup: {result.backup_path}[/dim]")


def _print_admin_led_states(states, indent="  "):
    """Render one list of AdminLedControlState lines."""
    for st in states:
        if st.always_active_count:
            colors = escape(", ".join(f"{c}×{n}" for c, n in st.colors.items()))
            console.print(
                f"{indent}[cyan]{st.friendly:<7}[/cyan] ({st.control}): "
                f"[green]lit[/green] in {st.always_active_count} groups — {colors}"
            )
        else:
            console.print(
                f"{indent}[cyan]{st.friendly:<7}[/cyan] ({st.control}): [dim]dark in-game[/dim]"
            )


@ledblinky_admin_leds_group.command("show")
@click.option("--emulator", default=None,
              help="Summarize just this console's games (default: every game).")
@click.option("--by-console", is_flag=True,
              help="Break the summary down per console instead of one total.")
def ledblinky_admin_leds_show(emulator, by_console):
    """Print which admin buttons light in-game, and in what colors.

    \b
    spindoctor ledblinky admin-leds show                  :: one total across all games
    spindoctor ledblinky admin-leds show --emulator MAME  :: just MAME
    spindoctor ledblinky admin-leds show --by-console      :: a line per console
    """
    from . import ledblinky as lb
    try:
        path = lb._controls_xml_path(_cfg())
        if by_console:
            per = lb.read_admin_led_state_by_emulator(_cfg())
        else:
            states = lb.read_admin_led_state(_cfg(), emulator=emulator)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)

    console.print(f"[blue bold]In-game admin LED controls[/blue bold]  {path}")
    if by_console:
        console.print("[dim](per console — a console with all-dark rows has no admin "
                      "controls; use 'admin-leds add --emulator <name>' to add them)[/dim]\n")
        for emu, states in per:
            lit = sum(s.always_active_count for s in states)
            tag = "" if lit else "  [dim](no admin LEDs)[/dim]"
            console.print(f"[bold]{emu}[/bold]{tag}")
            _print_admin_led_states(states, indent="    ")
        return

    scope = f" — [cyan]{emulator}[/cyan] only" if emulator else ""
    console.print(f"[dim]scope: {'one console' if emulator else 'all consoles'}{scope}[/dim]\n")
    _print_admin_led_states(states)
    console.print(
        "\n[dim]Change with: admin-leds set / randomize / add / remove. "
        "Per console: add --by-console or --emulator.[/dim]"
    )


@ledblinky_admin_leds_group.command("set")
@click.option("--exit", "exit_", default=None, metavar="COLOR|off",
              help="Exit button (UI_CANCEL): a color name to light it, or 'off'.")
@click.option("--pause", "pause_", default=None, metavar="COLOR|off",
              help="Pause button (UI_PAUSE): a color name to light it, or 'off'.")
@click.option("--select", "select_", default=None, metavar="COLOR|off",
              help="Select button (UI_SELECT): a color name to light it, or 'off'.")
@click.option("--search-off", "search_off", is_flag=True,
              help="Blank the Search button in-game (it shares Pause's control — "
                   "removes only Search's key, so Pause stays lit).")
@click.option("--lmouse-off", "lmouse_off", is_flag=True,
              help="Blank the Left Mouse button in-game.")
@click.option("--rmouse-off", "rmouse_off", is_flag=True,
              help="Blank the Right Mouse button in-game.")
@click.option("--search-on", "search_on", is_flag=True,
              help="Re-light the Search button in-game (adds its key back onto the "
                   "Pause control). Scope-sensitive — pair with --emulator.")
@click.option("--lmouse-on", "lmouse_on", is_flag=True,
              help="Light the Left Mouse button in-game (rides on the Pause control).")
@click.option("--rmouse-on", "rmouse_on", is_flag=True,
              help="Light the Right Mouse button in-game (rides on the Pause control).")
@click.option("--emulator", default=None,
              help="Limit to one emulator's games (default: every game).")
@click.option("--games", default=None, metavar="GAME1,GAME2,...",
              help="Only these games (as the wheel lists them). A game with no "
                   "control group of its own gets a copy of the emulator's DEFAULT "
                   "first, so the rest of the wheel is unchanged. A name that isn't "
                   "on the wheel is refused. Requires --emulator.")
@click.option("--game", "one_game", multiple=True, metavar="GAME",
              help="Same as --games for one game whose name may have a comma. "
                   "Repeat for more games.")
@click.option("--add-missing", is_flag=True,
              help="Also light Exit / Pause / Select in groups that have no such "
                   "control (adds it, with its own key). Without it those groups "
                   "are skipped.")
@_apply_backup_options("Commit writes (default: dry-run).", "Skip the automatic .bak backup.")
def ledblinky_admin_leds_set(exit_, pause_, select_, search_off, lmouse_off,
                             rmouse_off, search_on, lmouse_on, rmouse_on,
                             emulator, games, one_game, add_missing, apply_changes, no_backup):
    """Set uniform in-game admin colors/state across all games (default mode).

    Exit / Pause / Select take a color (light) or 'off' (dark). Search and the
    two mouse buttons aren't their own LED control — they only light because
    their key rides on another always-active control (Search's "/" rides on
    Pause) — so they're on/off toggles: --search-off removes just that key
    (Pause stays lit); --search-on adds it back. "On" is scope-sensitive: with
    no --emulator it lights the button on EVERY console, so pair it with
    --emulator to restore just one (dry-run first to see the group count).

    A button can only light if a port in LEDBlinkyInputMap.xml lists its key;
    one that has none is reported (give that port the key in LEDBlinky's
    Config Wizard).

    \b
    "Clean arcade" for GameCube — Exit + Pause lit, Select + Search dark:
      spindoctor ledblinky admin-leds set --select off --search-off --apply

    \b
    Undo — re-light Search on just GameCube:
      spindoctor ledblinky admin-leds set --search-on --emulator Nintendo_GameCube --apply

    \b
    One game only — Pause dark in one SNES game:
      spindoctor ledblinky admin-leds set --pause off --emulator Super_Nintendo_Entertainment_System --games "Super Mario World (USA)" --apply
    """
    from . import ledblinky as lb
    updates: "dict[str, object]" = {}
    for friendly, val in (("exit", exit_), ("pause", pause_), ("select", select_)):
        if val is not None:
            updates[friendly] = val
    off_buttons = [b for b, on in
                   (("search", search_off), ("lmouse", lmouse_off), ("rmouse", rmouse_off)) if on]
    on_buttons = [b for b, on in
                  (("search", search_on), ("lmouse", lmouse_on), ("rmouse", rmouse_on)) if on]
    if not updates and not off_buttons and not on_buttons:
        console.print("[red]Error:[/red] Set at least one button "
                      "(--exit / --pause / --select / --search-off|on / --lmouse-off|on / "
                      "--rmouse-off|on).")
        raise SystemExit(1)
    if on_buttons and not emulator:
        console.print("[yellow]Note:[/yellow] turning a button on with no --emulator lights it "
                      "on [bold]every[/bold] console. Add --emulator to target one.")
    game_list = [g.strip() for g in [*(games or "").split(","), *one_game] if g.strip()]
    if not apply_changes:
        console.print("[yellow bold][DRY RUN][/yellow bold] No files will be written.")
    try:
        result = lb.set_admin_led_controls(
            _cfg(), updates, off_buttons=off_buttons, on_buttons=on_buttons,
            emulator=emulator, dry_run=not apply_changes, backup=not no_backup,
            games=game_list, add_missing=add_missing,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)
    for friendly, keys in result.no_port.items():
        console.print(
            f"[yellow]Can't light {friendly} on this cabinet:[/yellow] no port in "
            f"LEDBlinkyInputMap.xml lists {keys}. Give that button's port the key in "
            "LEDBlinky's Config Wizard (Input Map), then run this again."
        )
    if result.groups_added:
        console.print(f"  [green]{result.groups_added}[/green] new per-game group(s) created")
    if result.controls_added:
        console.print(f"  [green]{result.controls_added}[/green] admin control(s) added "
                      "to groups that had none")
    if result.already_dark:
        console.print(
            f"[dim]Already dark in-game (no lit control found): "
            f"{', '.join(result.already_dark)}[/dim]"
        )
    if result.no_host:
        console.print(
            f"[dim]No host control to light (skipped): {', '.join(result.no_host)}[/dim]"
        )
    scope = emulator or "all emulators"
    if game_list:
        scope = f"{', '.join(game_list)} on {emulator}"
    _print_admin_led_result(result, scope)


@ledblinky_admin_leds_group.command("randomize")
@click.option("--buttons", default=None,
              help="Comma-separated buttons to randomize (exit,pause,select). "
                   "Default: all three.")
@click.option("--seed", default=0, show_default=True, type=int,
              help="Random seed — same seed reproduces the same colors.")
@click.option("--emulator", default=None,
              help="Limit to one emulator's games (default: every game).")
@click.option("--games", default=None, metavar="ROM1,ROM2,...",
              help="Only these ROMs, and force true per-game variety for them: "
                   "each gets its own control group (cloned from the emulator's "
                   "DEFAULT) so it draws its own random colors. Every other game "
                   "stays as it is. A name that isn't on the wheel is refused. "
                   "Requires --emulator.")
@click.option("--game", "one_game", multiple=True, metavar="GAME",
              help="Same as --games for one game whose name may have a comma. "
                   "Repeat for more games.")
@_apply_backup_options("Commit writes (default: dry-run).", "Skip the automatic .bak backup.")
def ledblinky_admin_leds_randomize(buttons, seed, emulator, games, one_game, apply_changes, no_backup):
    """Assign a random admin color per control group (per-game variety).

    Each control group gets its own random colors from Color-RGB.ini. Games
    that share their emulator's DEFAULT group all get that group's colors, so
    per-game variety only shows for games with their own control group — pass
    ``--games`` (with ``--emulator``) to force specific ROMs to get their own,
    and to change only those.
    Only colors change: a button turned off with ``admin-leds set`` stays dark.
    Re-run ``admin-leds set`` any time to go back to uniform colors.

    \b
    spindoctor ledblinky admin-leds randomize --apply
    spindoctor ledblinky admin-leds randomize --seed 7 --buttons exit,pause --apply
    spindoctor ledblinky admin-leds randomize --emulator MAME --games 005,pacman,galaga --apply
    """
    from . import ledblinky as lb
    button_list = [b.strip() for b in buttons.split(",") if b.strip()] if buttons else None
    game_list = [g.strip() for g in [*(games or "").split(","), *one_game] if g.strip()]
    if not apply_changes:
        console.print("[yellow bold][DRY RUN][/yellow bold] No files will be written.")
    try:
        result = lb.randomize_admin_led_controls(
            _cfg(), buttons=button_list, seed=seed, emulator=emulator, games=game_list,
            dry_run=not apply_changes, backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)
    if result.groups_added:
        console.print(f"  [green]{result.groups_added}[/green] new per-game group(s) created")
    scope = emulator or "all emulators"
    if game_list:
        scope = f"{', '.join(game_list)} on {emulator}"
    _print_admin_led_result(result, scope)


@ledblinky_admin_leds_group.command("add")
@click.option("--emulator", default=None,
              help="Console/emulator to add admin LEDs to (default: every emulator).")
@click.option("--exit", "exit_", default="Red", show_default=True, help="Color for the added Exit button.")
@click.option("--pause", "pause_", default="Yellow", show_default=True, help="Color for the added Pause button.")
@click.option("--select", "select_", default="Green", show_default=True, help="Color for the added Select button.")
@_apply_backup_options("Commit writes (default: dry-run).", "Skip the automatic .bak backup.")
def ledblinky_admin_leds_add(emulator, exit_, pause_, select_, apply_changes, no_backup):
    """Add the admin LED buttons to games/consoles that don't have them.

    Inserts always-active Exit/Pause/Select controls into every control group
    (in scope) that lacks them, so those admin buttons light in-game. Groups
    that already have them are left untouched. Great for a console whose games
    show no admin lights today.

    \b
    spindoctor ledblinky admin-leds add --emulator "Atari_2600" --apply
    spindoctor ledblinky admin-leds add --apply         :: every emulator
    """
    from . import ledblinky as lb
    if not apply_changes:
        console.print("[yellow bold][DRY RUN][/yellow bold] No files will be written.")
    try:
        result = lb.add_admin_led_controls(
            _cfg(), emulator=emulator,
            colors={"exit": exit_, "pause": pause_, "select": select_},
            dry_run=not apply_changes, backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)
    _print_admin_led_result(result, emulator or "all emulators")


@ledblinky_admin_leds_group.command("remove")
@click.option("--emulator", default=None,
              help="Console/emulator to remove admin LEDs from (default: every emulator).")
@_apply_backup_options("Commit writes (default: dry-run).", "Skip the automatic .bak backup.")
def ledblinky_admin_leds_remove(emulator, apply_changes, no_backup):
    """Remove the admin LED buttons (they go dark in-game).

    The inverse of ``add``: strips the always-active Exit/Pause/Select controls
    from control groups, so those buttons fall back to off during gameplay.

    \b
    spindoctor ledblinky admin-leds remove --emulator "Atari_2600" --apply
    """
    from . import ledblinky as lb
    if not apply_changes:
        console.print("[yellow bold][DRY RUN][/yellow bold] No files will be written.")
    try:
        result = lb.remove_admin_led_controls(
            _cfg(), emulator=emulator,
            dry_run=not apply_changes, backup=not no_backup,
        )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise SystemExit(1)
    _print_admin_led_result(result, emulator or "all emulators")


# ─── ledblinky lwax ────────────────────────────────────────────────────────────

@ledblinky_group.group("lwax")
def ledblinky_lwax_group():
    """Build raw (unsigned) .lwax animation files from LEDBlinkyInputMap.xml.

    \b
    Subcommands:
      fade        Generate a single color-cycle fade animation across wired controls
      batch       Generate the whole pattern library (~280 animated effects)
      cute        Build one smooth multi-color cute_* animation, or a new colorway
      flash-check Score .lwax files for flashing (strobe ... smooth); read-only
      calibrate   Light each control a distinct named color (button-mapping aid)

    IMPORTANT: the output is NOT signed and will not load in LedBlinky as-is.
    LedBlinky Config validates a per-file signature that cannot be reproduced
    outside its own tooling. To finish: open the generated file in
    LEDBlinkyAnimationEditor.exe (ships in <ledblinky_dir>\\Plugins\\LEDBlinky\\)
    and use Animation -> Save As with no edits -- the editor signs whatever it
    saves and rewrites the board IDs/attribute format to match its own
    LEDBlinkyInputMap.xml. See docs/cabinet-architecture-reference.md ->
    "LEDBlinky Animation Files (.lwax)" for the full story.

    Making an animation again replaces the file only if it is exactly what
    SpinDoctor wrote. One that was signed or changed since stays, and the new
    one is saved as <name>_2.
    """


def _parse_lwax_hex_color(value: str) -> "tuple[int, int, int]":
    from .ledblinky import ColorEntry

    entry = ColorEntry.from_hex("", value)
    return (entry.r, entry.g, entry.b)


@ledblinky_lwax_group.command("fade")
@click.option("--color", "hex_colors", multiple=True, required=True,
              help="Hex color (RRGGBB) to cycle through -- pass at least twice, "
                   "e.g. --color FF0000 --color 00FF00 --color 0000FF. "
                   "The animation loops back to the first color at the end.")
@click.option("--labels", default=None,
              help="Comma-separated control labels to animate (e.g. 'P1B1,P1B2'). "
                   "Default: every wired control found in LEDBlinkyInputMap.xml.")
@click.option("--steps-per-leg", default=48, show_default=True, type=int,
              help="Frames generated per color-to-color transition (higher = smoother/slower).")
@click.option("--duration-ms", default=40, show_default=True, type=int,
              help="Milliseconds each frame holds.")
@click.option("--name", default="fade", show_default=True,
              help="Base filename (without extension) when --output is not given.")
@click.option("--output", "output_path", type=click.Path(dir_okay=False), default=None,
              help="Write to this exact path instead of <output_dir>/LEDBlinky/lwax/<name>.lwax.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the file (default: dry-run preview).")
def ledblinky_lwax_fade(hex_colors, labels, steps_per_leg, duration_ms, name, output_path, apply_changes):
    """Generate a raw .lwax color-cycle fade animation.

    Prints the flash check tier too (see `lwax flash-check`).

    \b
    spindoctor ledblinky lwax fade --color FF0000 --color 00FF00 --color 0000FF
    spindoctor ledblinky lwax fade --color FF0000 --color 0000FF --labels P1B1,P1B2 --apply
    """
    config = _cfg()

    if len(hex_colors) < 2:
        err_console.print("[red]Need at least 2 --color values to cycle between.[/red]")
        sys.exit(1)

    from .lwax import build_color_cycle, parse_input_map
    from .lwax_flash import score_animation

    input_map_path = _lwax_input_map_or_exit(config)
    try:
        controllers = parse_input_map(input_map_path)
        colors = [_parse_lwax_hex_color(c) for c in hex_colors]
        label_list = [s.strip() for s in labels.split(",")] if labels else None
        animation = build_color_cycle(
            controllers,
            colors,
            steps_per_leg=steps_per_leg,
            duration_ms=duration_ms,
            labels=label_list,
        )
        score = score_animation(animation)  # also refuses a map with no wired controls
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    out_path = _lwax_output_path(config, output_path, name)

    target_labels = animation.as_wired(label_list) if label_list is not None else animation.labels
    console.print(f"Input map    : [cyan]{input_map_path}[/cyan]")
    console.print(f"Controllers  : {len(controllers)} ({', '.join(c.name + ' Id=' + c.id for c in controllers)})")
    console.print(f"Controls     : [cyan]{len(target_labels)}[/cyan] ({', '.join(sorted(target_labels))})")
    console.print(f"Colors       : {' -> '.join(hex_colors)} -> (loop)")
    console.print(f"Frames       : [cyan]{len(animation.frames)}[/cyan] @ {duration_ms}ms")
    console.print(f"Flash check  : {score.tier_title}")

    if not _write_or_preview_lwax(config, animation, out_path, apply_changes):
        return
    console.print(
        "\n[yellow]This file is not signed yet.[/yellow] Open it in "
        "[cyan]LEDBlinkyAnimationEditor.exe[/cyan] "
        "(<ledblinky_dir>\\Plugins\\LEDBlinky\\) and use "
        "[cyan]Animation -> Save As[/cyan] with no edits to sign it, "
        "then copy the result into <ledblinky_dir>\\lwa\\."
    )


@ledblinky_lwax_group.command("batch")
@click.option("--output", "output_dir", type=click.Path(), default=None,
              help="Directory to write into. Default: ~/Downloads/spindoctor-lwax-patterns.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Generate the files (default: dry-run preview).")
def ledblinky_lwax_batch(output_dir, apply_changes):
    """Generate the whole color-diverse pattern library (~280 raw .lwax files).

    \b
    22 effect families x 5 variants (fade, sweep, rain, radial pulse, cyclone,
    heartbeat, strobe, ripple, spiral, comet, lava-lamp, twinkle, candle, ...),
    each with one rainbow variant and slow/medium/fast timing, plus a breathe
    solid-color library and two color-cycle files. Every fixed-color variant
    uses a globally unique color. The fixed-color fill and drain files also
    get flash-free *_soft twins, and the 100 smooth cute_* files (20 patterns,
    5 colorways each; see `lwax cute`) are included. The output is
    deterministic.

    Running it again updates the files it made in that folder before. Any it
    didn't make, or that were signed or changed since, are left alone.

    \b
    spindoctor ledblinky lwax batch            :: preview (writes nothing)
    spindoctor ledblinky lwax batch --apply    :: generate into ~/Downloads/...
    """
    config = _cfg()

    from . import lwax_patterns
    input_map_path = _lwax_input_map_or_exit(config)

    out_dir = Path(output_dir) if output_dir else lwax_patterns.default_output_dir()

    console.print(f"Input map    : [cyan]{input_map_path}[/cyan]")
    console.print(f"Output dir   : [cyan]{out_dir}[/cyan]")

    try:
        from .lwax import parse_input_map
        controllers = parse_input_map(Path(input_map_path))
        batch = lwax_patterns.build_batch(controllers)
    except (ValueError, RuntimeError) as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)
    plan = lwax_patterns.plan_output(batch, out_dir)

    def some(names: list[str]) -> str:
        more = f" and {len(names) - 10} more" if len(names) > 10 else ""
        return escape(", ".join(names[:10])) + more

    if plan.remove:
        console.print(f"{'Removing' if apply_changes else 'Would remove'} [red]{len(plan.remove)}[/red] "
                      f"file(s) of an earlier batch that this one no longer has: "
                      f"{some(plan.remove)}")
    if plan.keep:
        console.print(f"Leaving [yellow]{len(plan.keep)}[/yellow] file(s) alone that were signed or changed, or "
                      f"weren't made by this command: {some(plan.keep)}\n"
                      f"[dim]To get a fresh copy of one, move it away and run this again.[/dim]")

    if not apply_changes:
        console.print(
            f"\n[yellow]Would write {len(plan.write)} of the library's {len(batch.files)} files "
            "here[/yellow]: raw (unsigned) .lwax animations (22 effect families x 5, a breathe "
            "color library, 2 color-cycle files, flash-free fill/drain twins and 100 cute_* "
            "files) and a README.md."
        )
        console.print("[dim]Dry-run — pass --apply to write the files.[/dim]")
        return

    lwax_patterns.write_output(batch, plan, out_dir)
    console.print(f"\n[green]Wrote {len(plan.write)} files[/green] to {out_dir}")
    console.print(
        "\n[yellow]These files are not signed yet.[/yellow] For each one you want, open "
        "it in [cyan]LEDBlinkyAnimationEditor.exe[/cyan] and use "
        "[cyan]Animation -> Save As[/cyan] (no edits), then copy into "
        "<ledblinky_dir>\\lwa\\. See the folder's README.md for details."
    )


def _lwax_output_path(config, output_path, name) -> Path:
    if output_path:
        return Path(output_path)
    if not name or win_safe_stem(name) != name:
        err_console.print(
            f"[red]{escape(repr(name))} can't be used as a file name.[/red] "
            "Give --name a plain name with no folder in it."
        )
        sys.exit(1)
    if config.output_dir:
        return Path(config.output_dir) / "LEDBlinky" / "lwax" / f"{name}.lwax"
    err_console.print(
        "[red]Pass --output PATH, or configure output_dir "
        "(spindoctor config set output_dir <path>).[/red]"
    )
    sys.exit(1)


def _write_or_preview_lwax(config, animation, path, apply_changes):
    from . import lwax_patterns
    from .ledblinky import read_ledblinky_settings_keys

    data = animation.render().encode("utf-8")
    wanted, path = path, lwax_patterns.free_to_write(path, data)
    if path != wanted:
        console.print(f"\n[yellow]{escape(wanted.name)} was signed or changed, or wasn't made by SpinDoctor, "
                      f"so it stays as it is.[/yellow] This one gets the name {escape(path.name)}.")
        played = (Path(value.replace("\\", "/")).name for value in read_ledblinky_settings_keys(config).values())
        if wanted.name.lower() in (name.lower() for name in played):
            console.print(f"LEDBlinky's Settings.ini still plays {escape(wanted.name)}. To play the new one, sign it, "
                          "copy it to the lwa folder, and pick it under Settings.ini on the LEDBlinky page, or with "
                          "ledblinky patch-settings.")
    if not apply_changes:
        console.print(f"\n[yellow]Would write:[/yellow] {path}")
        console.print("[dim]Dry-run — pass --apply to write the file.[/dim]")
        return False

    lwax_patterns.write_animation(path, data)
    console.print(f"\n[green]Wrote:[/green] {path}")
    return True


def _lwax_input_map_or_exit(config) -> Path:
    """The input map the way `lwax batch` finds it: the configured
    ledblinky_dir, else a ~/Downloads export, else the committed reference
    copy. Exits 1 when there's none."""
    from . import lwax_patterns
    from .lwax import resolve_input_map_path

    input_map_path = None
    try:
        input_map_path = resolve_input_map_path(config)
        if not Path(input_map_path).exists():
            input_map_path = None
    except ValueError:
        input_map_path = None
    input_map_path = lwax_patterns.resolve_input_map(input_map_path)
    if input_map_path is None:
        err_console.print(
            "[red]No LEDBlinkyInputMap.xml found.[/red] Configure ledblinky_dir "
            "(spindoctor config set ledblinky_dir <path>), or drop a copy in ~/Downloads."
        )
        sys.exit(1)
    return Path(input_map_path)


def _lwax_hex(color) -> str:
    """A 0-48 color as the RRGGBB hex that `--color` accepts."""
    from .ledblinky import ColorEntry

    return ColorEntry("", round(color[0]), round(color[1]), round(color[2])).to_hex().lstrip("#")


def _cute_list_json() -> dict:
    """The patterns and built-in themes as data, for the GUI's pickers.

    Colors are the RRGGBB hex that ``--color`` accepts. Hex is rounded from
    the 0-48 scale, so pass a slot back only when it was changed: the built-in
    colors are what the theme already uses.
    """
    from .lwax_cute import CUTE_PATTERNS, CUTE_THEMES

    flags = ("--color", "--color2", "--color3")
    patterns = []
    for pattern in CUTE_PATTERNS.values():
        slots = []
        for flag, (_slot_name, slot) in zip(flags, pattern.slots()):
            slots.append(None if slot is None else {
                "flag": flag, "meaning": slot.meaning, "count": slot.count_text(),
                "min": slot.min_count, "max": slot.max_count,
            })
        patterns.append({"key": pattern.key, "family": pattern.family,
                         "uses_seed": pattern.uses_seed, "slots": slots})
    themes = [{
        "name": t.name, "title": t.title, "blurb": t.blurb, "pattern": t.pattern,
        "colors": [[_lwax_hex(c) for c in getattr(t, slot)] for slot in ("p1", "p2", "p3")],
        "seed": t.seed,
    } for t in CUTE_THEMES]
    return {"patterns": patterns, "themes": themes}


def _print_cute_list() -> None:
    from .lwax_cute import CUTE_PATTERNS, CUTE_THEMES

    console.print("[bold]Cute patterns[/bold] (pass the key to --pattern; it starts from the original colors):\n")
    for pattern in CUTE_PATTERNS.values():
        extra = "  [dim](uses --seed)[/dim]" if pattern.uses_seed else ""
        console.print(f"[cyan]{pattern.key}[/cyan]  {pattern.family}{extra}")
        for flag, (_slot_name, slot) in zip(("--color ", "--color2", "--color3"), pattern.slots()):
            if slot is not None:
                console.print(f"    {flag}  {slot.meaning} ({slot.count_text()})")
        themes = [t for t in CUTE_THEMES if t.pattern == pattern.key]
        console.print("    themes:  " + ", ".join(f"{t.name} ({t.title})" for t in themes))
    console.print(
        "\n[dim]Colors are hex RRGGBB, repeated once per color. To see a theme's colors, "
        "preview it: spindoctor ledblinky lwax cute --theme <name>[/dim]"
    )


@ledblinky_lwax_group.command("cute")
@click.option("--list", "list_only", is_flag=True,
              help="List the patterns, what each color slot means, and the 100 built-in themes.")
@click.option("--json", "as_json", is_flag=True,
              help="With --list: print the patterns and themes (with their colors) as JSON.")
@click.option("--theme", "theme_name", default=None,
              help="Start from a built-in theme, e.g. cute_koi_moonlight (see --list).")
@click.option("--pattern", "pattern_key", default=None,
              help="Start from a pattern's original colors, e.g. koi_pond (see --list).")
@click.option("--color", "colors1", multiple=True,
              help="Main palette color (hex RRGGBB); repeat once per color. Replaces the whole main palette.")
@click.option("--color2", "colors2", multiple=True,
              help="Second slot color: a background or second palette, depending on the pattern (see --list).")
@click.option("--color3", "colors3", multiple=True,
              help="Third slot color (only koi_pond uses it: its two water colors).")
@click.option("--seed", type=int, default=None,
              help="Seed for the patterns that place things at random (fireflies, sprinkles, petals, ...).")
@click.option("--name", default=None,
              help="File name without .lwax. Default: the theme's name, or <theme>_custom once anything is changed.")
@click.option("--output", "output_path", type=click.Path(dir_okay=False), default=None,
              help="Write to this exact path instead of <output_dir>/LEDBlinky/lwax/<name>.lwax.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the file (default: dry-run preview).")
def ledblinky_lwax_cute(list_only, as_json, theme_name, pattern_key, colors1, colors2, colors3, seed, name,
                        output_path, apply_changes):
    """Build a smooth multi-color cute_* animation, or a new colorway of one.

    Each of the 20 patterns takes a theme: --color sets its main palette,
    --color2 / --color3 its backgrounds or second palette, and --seed its
    random placement. Start from a built-in theme (--theme) or a pattern's
    original colors (--pattern); only the slots you pass are replaced.
    `--list` says what each pattern reads from each slot. The 100 built-in
    themes are also part of `lwax batch`. Prints the flash check tier too.

    \b
    spindoctor ledblinky lwax cute --list
    spindoctor ledblinky lwax cute --list --json
    spindoctor ledblinky lwax cute --theme cute_koi_moonlight --apply
    spindoctor ledblinky lwax cute --pattern gumball_roll --color FF0000 --color FFC000 --color 00C0FF --name cute_gumball_mine --apply
    spindoctor ledblinky lwax cute --theme cute_firefly_meadow --seed 42 --apply
    """
    if as_json and not list_only:
        err_console.print("[red]--json only works with --list.[/red]")
        sys.exit(1)
    if list_only:
        if as_json:
            click.echo(json.dumps(_cute_list_json(), indent=2))
        else:
            _print_cute_list()
        return

    config = _cfg()

    from . import lwax_cute
    from .lwax import parse_input_map
    from .lwax_flash import score_animation
    from .lwax_patterns import slugify

    if not theme_name and not pattern_key:
        err_console.print("[red]Pass --theme or --pattern (see --list).[/red]")
        sys.exit(1)

    input_map_path = _lwax_input_map_or_exit(config)
    try:
        if theme_name:
            base = lwax_cute.find_theme(theme_name)
            if pattern_key and pattern_key.strip().lower() not in (base.pattern, f"cute_{base.pattern}"):
                raise ValueError(f"{base.name} is a {base.pattern} theme; drop --pattern or pick another theme.")
        else:
            key = pattern_key.strip().lower()
            key = key[len("cute_"):] if key.startswith("cute_") else key
            if key not in lwax_cute.CUTE_PATTERNS:
                raise ValueError(f"Unknown cute pattern '{pattern_key}'. Known: {', '.join(lwax_cute.CUTE_PATTERNS)}")
            base = lwax_cute.CUTE_THEMES_BY_NAME[f"cute_{key}"]
        changes = {}
        for slot_name, values in (("p1", colors1), ("p2", colors2), ("p3", colors3)):
            if values:
                changes[slot_name] = [_parse_lwax_hex_color(v) for v in values]
        if seed is not None:
            changes["seed"] = seed
        file_name = slugify(name) if name else (f"{base.name}_custom" if changes else base.name)
        if not file_name:
            raise ValueError("--name needs at least one letter or digit.")
        theme = base.with_changes(name=file_name, **changes)
        pattern = lwax_cute.CUTE_PATTERNS[theme.pattern]
        pattern.check(theme, slot_labels={"p1": "--color", "p2": "--color2", "p3": "--color3"})
        controllers = parse_input_map(input_map_path)
        animation = lwax_cute.build_cute(controllers, theme)
        score = score_animation(animation)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    out_path = _lwax_output_path(config, output_path, file_name)

    frame_ms = animation.frames[0].duration_ms
    console.print(f"Input map    : [cyan]{input_map_path}[/cyan]")
    console.print(f"Pattern      : {pattern.family} ([cyan]{pattern.key}[/cyan]), from {base.name}")
    for flag, (slot_name, slot) in zip(("--color ", "--color2", "--color3"), pattern.slots()):
        if slot is not None:
            hexes = " ".join(_lwax_hex(c) for c in getattr(theme, slot_name))
            console.print(f"{flag}     : {hexes}  [dim]{slot.meaning}[/dim]")
    if pattern.uses_seed:
        console.print(f"Seed         : {theme.seed}")
    elif seed is not None:
        console.print(f"[dim]--seed has no effect: {pattern.key} places nothing at random.[/dim]")
    console.print(f"Frames       : [cyan]{len(animation.frames)}[/cyan] @ {frame_ms}ms "
                  f"({len(animation.frames) * frame_ms / 1000:.1f} s loop)")
    console.print(f"Flash check  : {score.tier_title}")

    if not _write_or_preview_lwax(config, animation, out_path, apply_changes):
        return
    console.print(
        "\n[yellow]This file is not signed yet.[/yellow] Open it in "
        "[cyan]LEDBlinkyAnimationEditor.exe[/cyan] and use "
        "[cyan]Animation -> Save As[/cyan] with no edits to sign it, "
        "then copy the result into <ledblinky_dir>\\lwa\\."
    )


@ledblinky_lwax_group.command("flash-check")
@click.argument("paths", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path))
def ledblinky_lwax_flash_check(paths):
    """Score .lwax animations for flashing. Read-only.

    Pass files or folders (each folder's own *.lwax files, not its
    subfolders). Each file is replayed against LEDBlinkyInputMap.xml and
    sorted into a tier, worst first:

    \b
      Strobe       the whole panel flashes 2.5+ times a second
      Fast blink   half the panel or more hard-cuts together 4+ times a second
      Borderline   lockstep cuts 1.5+ times a second, or 2+ panel flashes in 1 s
      Fast motion  2.5+ hard cuts per button per second, no panel flashing
      Smooth       everything else

    Columns: whole-panel flashes per second (Flash/s) and in the busiest
    second (Worst 1s), times per second half the panel hard-cuts together
    (Sync/s), and hard cuts per button per second (Cuts/LED/s). A hard cut
    is a channel jumping by a third of full brightness or more in one frame.
    The loop wraps, so a snap back to the first frame counts. Works on raw
    and editor-signed files.

    \b
    spindoctor ledblinky lwax flash-check "%USERPROFILE%\\Downloads\\spindoctor-lwax-patterns"
    spindoctor ledblinky lwax flash-check cute_koi_pond.lwax strobe_lime_slow.lwax
    """
    config = _cfg()

    from .lwax import parse_input_map
    from .lwax_flash import TIER_TITLES, score_lwax

    input_map_path = _lwax_input_map_or_exit(config)
    try:
        controllers = parse_input_map(input_map_path)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    files = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".lwax"))
        else:
            files.append(path)
    if not files:
        err_console.print("[red]No .lwax files found.[/red]")
        sys.exit(1)

    order = list(TIER_TITLES)
    scored = []
    for path in files:
        try:
            scored.append((path, score_lwax(path, controllers)))
        except (OSError, ValueError) as e:
            err_console.print(f"[yellow]Skipped {path.name}:[/yellow] {escape(str(e))}")
    if not scored:
        sys.exit(1)
    scored.sort(key=lambda item: (order.index(item[1].tier), item[0].name.lower()))

    console.print(f"Input map    : [cyan]{input_map_path}[/cyan]")
    # Short headers so the file names fit; the docstring above says what each means.
    tbl = Table(box=box.ROUNDED)
    tbl.add_column("File", overflow="fold")
    tbl.add_column("Tier", no_wrap=True)
    tbl.add_column("Flash/s", justify="right")
    tbl.add_column("Worst 1s", justify="right")
    tbl.add_column("Sync/s", justify="right")
    tbl.add_column("Cuts/LED/s", justify="right")
    tier_style = {"strobe": "red", "blink": "red", "borderline": "yellow", "busy": "cyan", "smooth": "green"}
    for path, score in scored:
        tbl.add_row(
            escape(path.name),
            f"[{tier_style[score.tier]}]{score.tier_title}[/{tier_style[score.tier]}]",
            f"{score.panel_flash_hz:g}",
            f"{score.panel_worst_1s:g}",
            f"{score.sync_blink_hz:g}",
            f"{score.snaps_per_led_hz:g}",
        )
    console.print(tbl)
    counts = {tier: sum(1 for _p, s in scored if s.tier == tier) for tier in order}
    console.print(", ".join(f"{TIER_TITLES[t]}: {n}" for t, n in counts.items() if n))


@ledblinky_lwax_group.command("calibrate")
@click.option("--labels", default=None,
              help="Comma-separated control labels to light (e.g. "
                   "'SELECT,EXIT,SEARCH'). Default: the admin row "
                   "(LMOUSE, RMOUSE, SELECT, EXIT, SEARCH, PAUSE).")
@click.option("--name", default="calibrate_admin", show_default=True,
              help="Base filename (without extension) when --output is not given.")
@click.option("--output", "output_path", type=click.Path(dir_okay=False), default=None,
              help="Write to this exact path instead of <output_dir>/LEDBlinky/lwax/<name>.lwax.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the file (default: dry-run preview).")
def ledblinky_lwax_calibrate(labels, name, output_path, apply_changes):
    """Light each control a distinct, named color to map buttons to positions.

    Builds a static `.lwax` that holds each chosen control at a unique color
    (red, green, blue, yellow, magenta, cyan, ...) and prints the legend of
    which color went to which label. Sign it (Animation Editor Save As),
    assign it as the FE or screen-saver animation with LightFEControls=0, and
    report back which physical button shows which color.

    \b
    spindoctor ledblinky lwax calibrate                       :: the 6 admin buttons
    spindoctor ledblinky lwax calibrate --apply
    spindoctor ledblinky lwax calibrate --labels P1B1,P1B2,P1B3 --name cal_p1 --apply
    """
    config = _cfg()

    from . import lwax_patterns
    from .lwax import parse_input_map

    input_map_path = _lwax_input_map_or_exit(config)

    try:
        controllers = parse_input_map(Path(input_map_path))
        label_list = [s.strip() for s in labels.split(",") if s.strip()] if labels else None
        animation, legend = lwax_patterns.build_calibration(controllers, labels=label_list)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    out_path = _lwax_output_path(config, output_path, name)

    console.print(f"Input map    : [cyan]{input_map_path}[/cyan]")
    console.print("\n[bold]Calibration legend[/bold] (physical label -> color):")
    for label, color_name in legend:
        console.print(f"  [cyan]{label:<10}[/cyan] = {color_name}")

    if not _write_or_preview_lwax(config, animation, out_path, apply_changes):
        return
    console.print(
        "\n[yellow]Not signed yet.[/yellow] Open in [cyan]LEDBlinkyAnimationEditor.exe[/cyan] -> "
        "[cyan]Save As[/cyan] (no edits), copy into <ledblinky_dir>\\lwa\\, assign it as the FE "
        "or screen-saver animation, and set [cyan]LightFEControls=0[/cyan] so nothing overrides "
        "the calibration colors. Then compare the panel to the legend above."
    )


# ─── add-system ───────────────────────────────────────────────────────────────

# HyperSpin Main Menu media slots that we know how to fetch from ScreenScraper.
SYSTEM_MEDIA_SLOTS = ("wheel", "background", "video")


def _check_system_name(name: str) -> None:
    """Exit with a message when *name* can't be the name of a folder."""
    if name.lower() == "main menu":
        err_console.print("[red]Main Menu is HyperSpin's own menu, not a system.[/red] Pick another name.")
        sys.exit(1)
    if name and win_safe_folder(name) == name:
        return
    bad = " ".join(ch for ch in _WIN_FILENAME_FORBIDDEN if ch in name)
    err_console.print(
        f"[red]{escape(repr(name))} can't be used as a system name:[/red] "
        "ROMs, database and media go in folders with this name, and Windows doesn't allow "
        + (f"{bad} in one." if bad else "it as a folder name.")
    )
    sys.exit(1)


@cli.command("add-system")
@click.argument("system_name")
@click.option("--no-menu", is_flag=True, help="Skip the Main Menu upsert step.")
@click.option("--no-system-media", is_flag=True,
              help="Skip downloading wheel/background/video for the new system.")
@click.option("--no-db", is_flag=True,
              help="Skip building the per-system database from ROMs.")
@click.option("--no-game-media", is_flag=True,
              help="Skip per-game media fetch for the new system.")
@click.option("--pick-media", "pick_media", is_flag=True,
              help="Interactively preview & pick when a slot has multiple candidates.")
@click.option("--source", default=None,
              type=click.Choice(["screenscraper", "thegamesdb"]),
              help="Use only this scraper (default: provider order from config).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Stage the HyperSpin files (Databases, Media, Settings) in this "
                   "folder instead of the live HyperSpin folder.")
def add_system(system_name, no_menu, no_system_media, no_db, no_game_media,
               pick_media, source, apply_changes, output_dir):
    """Bootstrap a top-level console end-to-end (e.g. PS3, Dreamcast).

    Scaffolds the ROM/database folders, adds the Main Menu entry, downloads
    wheel/background/video for the system tile, builds the games database
    from the ROMs you've already placed in <roms_dir>/<SYSTEM>/, and runs
    per-game media fetch for the new system.

    \b
    Examples:
      spindoctor add-system "Sony Playstation 3"           # dry-run preview
      spindoctor add-system "Sony Playstation 3" --apply   # commit
      spindoctor add-system Dreamcast --pick-media --apply
      spindoctor add-system PS3 --no-game-media --apply
    """
    from .audit import build_stub_entry, find_system_roms
    from .media import MediaDownloader
    from .rocketlauncher import (
        fill_default_theme,
        upsert_main_menu_system,
        write_hyperspin_system_ini,
    )
    from .scraper import MetadataError, build_client

    _check_system_name(system_name)
    config = _checked_cfg()

    out_base = Path(output_dir) if output_dir else None

    _print_dry_run(apply_changes)

    console.print(Panel(f" add-system: {system_name} ", style="bold blue"))
    if out_base:
        console.print(f"[dim]Staging under {out_base}, laid out like the HyperSpin folder "
                      f"(Databases, Media, Settings); nothing is written in the live one.[/dim]")

    # 1. Scaffold folders ──────────────────────────────────────────────────────
    rom_dir = Path(config.roms_dir) / system_name
    db_base = out_base / "Databases" if out_base else config.databases_dir
    db_dir = db_base / system_name

    console.print("[blue bold]1. Scaffold folders[/blue bold]")
    for d in (rom_dir, db_dir):
        if d.exists():
            console.print(f"  [dim]exists:[/dim] {d}")
        elif out_base and d == rom_dir:
            # The games folder is the user's, not part of what is staged.
            console.print(f"  [yellow]not created while staging:[/yellow] {d}")
        elif not apply_changes:
            console.print(f"  [yellow]would create:[/yellow] {d}")
        else:
            d.mkdir(parents=True, exist_ok=True)
            console.print(f"  [green]+[/green] {d}")

    # 2. Main Menu upsert ──────────────────────────────────────────────────────
    if no_menu:
        console.print("[dim]2. Main Menu upsert — skipped.[/dim]")
    else:
        console.print("\n[blue bold]2. Main Menu upsert[/blue bold]")
        if not apply_changes:
            from .rocketlauncher import _read_main_menu_entries
            menu_path = db_base / "Main Menu" / "Main Menu.xml"
            copied = bool(out_base) and not menu_path.exists()
            listed_in = config.databases_dir / "Main Menu" / "Main Menu.xml" if copied else menu_path
            listed = [name for name, _attrs in _read_main_menu_entries(listed_in)
                      if name.lower() == system_name.strip().lower()]
            if listed:
                spelled = f" as '{listed[0]}'" if listed[0] != system_name else ""
                console.print(f"  [dim]already present in {listed_in}{spelled}[/dim]")
            else:
                copy_note = " [dim](a copy of the live Main Menu)[/dim]" if copied else ""
                console.print(f"  [yellow]would add[/yellow] '{system_name}' to {menu_path}{copy_note}")
        else:
            path, added = upsert_main_menu_system(system_name, config, out_base)
            if added:
                console.print(f"  [green]+[/green] added to {path}")
            else:
                console.print(f"  [dim]already present in {path}[/dim]")

        # HyperSpin needs Settings/<system>.ini to open the wheel; without it it
        # reports "Cannot find <system>.ini" on selection.  Idempotent — only
        # writes when absent, so HyperHQ/user customizations are never clobbered.
        # With --output-dir both go under it when the live folder hasn't got
        # them (as with the Main Menu); one the live folder has is left alone.
        hs_dir = getattr(config, "hyperspin_dir", None)
        if hs_dir:
            hs_base = Path(hs_dir)
            hs_ini_path = hs_base / "Settings" / f"{system_name}.ini"
            if out_base and not hs_ini_path.exists():
                hs_ini_path = out_base / "Settings" / f"{system_name}.ini"
            if not apply_changes:
                if hs_ini_path.exists():
                    console.print(f"  [dim]HyperSpin settings exists:[/dim] {hs_ini_path}")
                else:
                    console.print(f"  [yellow]would write[/yellow] HyperSpin settings: {hs_ini_path}")
            else:
                written = write_hyperspin_system_ini(system_name, hs_ini_path.parent.parent)
                if written is not None:
                    console.print(f"  [green]+[/green] HyperSpin settings: {written}")
                else:
                    console.print(f"  [dim]HyperSpin settings already present: {hs_ini_path}[/dim]")

            # Default console theme: HyperSpin falls back to
            # Media/<system>/Themes/default.zip for games with no theme of
            # their own.  Install the bundled blank theme when absent so the
            # new console's games render instead of showing a blank screen.
            theme_base = hs_base
            default_zip = hs_base / "Media" / system_name / "Themes" / "default.zip"
            if out_base and not default_zip.exists():
                theme_base = out_base
                default_zip = out_base / "Media" / system_name / "Themes" / "default.zip"
            if not apply_changes:
                if default_zip.exists():
                    console.print(f"  [dim]default theme exists:[/dim] {default_zip}")
                else:
                    console.print(f"  [yellow]would write[/yellow] default theme: {default_zip}")
            else:
                from .video_box import screen_size as _hs_screen
                # A staged theme's video box is sized for the live HyperSpin's screen.
                status = fill_default_theme(theme_base, system_name, screen=_hs_screen(hs_base))
                if status == "installed":
                    console.print(f"  [green]+[/green] default theme: {default_zip}")
                elif status == "skipped":
                    console.print(f"  [dim]default theme already present: {default_zip}[/dim]")

    # 3. System-level media ────────────────────────────────────────────────────
    if no_system_media:
        console.print("[dim]3. System-level media — skipped.[/dim]")
    else:
        console.print("\n[blue bold]3. System-level media[/blue bold]")
        try:
            client = build_client(config, source)
        except MetadataError as e:
            err_console.print(f"  [red]{e}[/red]")
            client = None

        if client is None or not hasattr(client, "fetch_system_media"):
            console.print(
                "  [yellow]System media fetch requires ScreenScraper.[/yellow]"
            )
        else:
            try:
                slots = client.fetch_system_media(system_name)
            except MetadataError as e:
                err_console.print(f"  [red]{e}[/red]")
                slots = {}

            if not slots:
                console.print(f"  [yellow]No system media available for {system_name}.[/yellow]")
            else:
                downloader = MediaDownloader(config, output_dir_override=out_base)
                for slot in SYSTEM_MEDIA_SLOTS:
                    cands = slots.get(slot, [])
                    if not cands:
                        console.print(f"  [dim]{slot}:[/dim] none")
                        continue
                    dest = downloader.system_media_path(system_name, slot)
                    if not apply_changes:
                        console.print(
                            f"  [yellow]would fetch[/yellow] {slot}  "
                            f"({len(cands)} candidate(s)) → {dest}"
                        )
                        continue
                    if pick_media and len(cands) > 1:
                        r = downloader.download_with_picker(
                            system_name, system_name, slot, cands, dest,
                            interactive=True,
                        )
                    else:
                        r = downloader.download_to_path(
                            dest, cands[0].url,
                            label=system_name, media_type=slot,
                        )
                    _print_dl_result(slot, r)

    # 4. Build the games database ──────────────────────────────────────────────
    if no_db:
        console.print("[dim]4. Games database — skipped.[/dim]")
    else:
        console.print("\n[blue bold]4. Games database[/blue bold]")
        db = load_database(system_name, config.databases_dir)
        # Where RocketLauncher looks (its Rom_Path and Rom_Extension), as
        # update-db does, so a wheel of .rar ROMs isn't "empty".
        roms = find_system_roms(system_name, config, list(db.games())).roms
        if not roms:
            console.print(f"  [yellow]No ROMs found in {rom_dir} — drop ROMs in and re-run.[/yellow]")
        else:
            existing = set(db.games().keys())
            hidden = {n.lower() for n in db.commented_out_names()}
            left_out = [r for r in roms if r not in existing and r.lower() in hidden]
            ignored = [r for r in roms if r not in existing and config.is_ignored(r, system_name)]
            if ignored:
                console.print(f"  [dim]· {len(ignored)} ROM(s) on the ignore list left out[/dim]")
            skip = existing.union(left_out, ignored)
            new_count = 0
            for rom_name in sorted(roms):
                if rom_name in skip:
                    continue
                stub = build_stub_entry(
                    rom_name,
                    strip_variants=config.strip_variant_tags_in_display_name,
                    system_name=system_name,
                )
                if not apply_changes:
                    console.print(f"  [yellow]+[/yellow] would add stub: {rom_name}")
                else:
                    db.upsert_game(stub)
                new_count += 1
            _warn_zero_names(system_name, (r for r in roms if r not in skip))
            _note_commented_out(left_out)
            if apply_changes and new_count:
                saved = _save_system_db(db, config, system_name, out_base)
                console.print(f"  [green]+[/green] {new_count} stub(s) → {saved}")
            elif new_count:
                console.print(f"  [yellow]would add {new_count} stub(s)[/yellow]")
            else:
                console.print("  [green]Database already in sync with ROMs.[/green]")

    # 5. Per-game media fetch ──────────────────────────────────────────────────
    if no_game_media:
        console.print("[dim]5. Per-game media — skipped.[/dim]")
        _note_no_rl_settings(config, system_name, out_base)
        return
    console.print("\n[blue bold]5. Per-game media[/blue bold]")
    extra = ["--system", system_name]
    if pick_media:
        extra.append("--pick-media")
    if apply_changes:
        extra.append("--apply")
    if output_dir:
        extra.extend(["--output-dir", str(output_dir)])
    if source:
        extra.extend(["--source", source])
    console.print(f"  [dim]running:[/dim] spindoctor fetch-media {' '.join(extra)}")
    try:
        cli.main(args=["fetch-media", *extra], standalone_mode=False, prog_name="spindoctor")
    except SystemExit as exc:
        if exc.code:
            raise
    finally:
        _note_no_rl_settings(config, system_name, out_base)


def _note_no_rl_settings(config: Config, system_name: str, out_base: Optional[Path]) -> None:
    """Name the step that is left when RocketLauncher can't start *system_name* yet."""
    from .rocketlauncher import _read_system_default_emulator, guess_emulator

    # add-pc-system writes a PC system's RocketLauncher settings itself.
    if (out_base or not config.rocketlauncher_dir or guess_emulator(system_name).lower() == "pclauncher"
            or _read_system_default_emulator(system_name, Path(config.rocketlauncher_dir))):
        return
    console.print(
        f"\n[yellow bold]Still to do:[/yellow bold] RocketLauncher has no settings for "
        f"{escape(system_name)} yet, so it can't start its games. This command doesn't write them. Run:"
    )
    console.print(
        f'  [cyan]spindoctor generate-config --system "{escape(system_name)}" --no-main-menu --apply[/cyan]'
        "  (GUI: Migration > Fix paths > Update RocketLauncher INIs)", soft_wrap=True,
    )


def _print_dl_result(slot: str, r) -> None:
    if r.skipped and r.success:
        console.print(f"  [dim]·[/dim] {slot}: already present at {r.path}")
    elif r.skipped:
        console.print(f"  [yellow]·[/yellow] {slot}: skipped ({r.error})")
    elif r.success:
        console.print(f"  [green]+[/green] {slot}: {r.path}")
    else:
        console.print(f"  [red]✗[/red] {slot}: {r.error}")
        _mark_failed()


# ─── add-pc-system / pc-rename ────────────────────────────────────────────────

# Default overrides for a brand-new PC/Windows/Steam library.  Writes
# settings.json so every other code path (audit, scraper, organize,
# rocketlauncher) immediately treats the system like a PC library.
PC_DEFAULT_OVERRIDES: dict = {
    "rom_extensions": [".exe", ".lnk", ".url", ".bat"],
    "layout": "flat",
    "emulator": "PCLauncher",
    "recursive_scan": True,
    "title_strategy": "smart",
}


def _ensure_pc_overrides(config: Config, system_name: str) -> dict:
    """Merge PC defaults into ``system_overrides[system_name]`` (preserves
    existing user-set keys) and persist.  Returns the merged entry."""
    overrides = dict(config.system_overrides)
    entry = dict(overrides.get(system_name, {}))
    for k, v in PC_DEFAULT_OVERRIDES.items():
        entry.setdefault(k, v)
    overrides[system_name] = entry
    config.system_overrides = overrides
    save_config(config)
    return entry


def _why_not_a_pc_system(system_name: str, config: Config) -> str:
    """What makes *system_name* a ROM system, or "" when the PC settings are safe for it."""
    from .config import get_rom_extensions
    from .rocketlauncher import EMULATOR_MAP, _read_system_default_emulator

    pc_types = {*PC_DEFAULT_OVERRIDES["rom_extensions"], ".ini"}
    emulator = (_read_system_default_emulator(system_name, Path(config.rocketlauncher_dir))
                if config.rocketlauncher_dir else "")
    if emulator:
        return "" if emulator.lower() == "pclauncher" else f"RocketLauncher starts its games with {emulator}."
    override = config.system_overrides.get(system_name) or {}
    emulator = str(override.get("emulator") or "")
    if emulator:
        return "" if emulator.lower() == "pclauncher" else f"its emulator is set to {emulator}."
    own_types = {f".{str(e).lower().lstrip('.')}" for e in override.get("rom_extensions") or ()}
    if own_types:
        return "" if own_types & pc_types else f"its games are set to be {', '.join(sorted(own_types))} files."
    known = EMULATOR_MAP.get(system_name.lower(), "")
    folder = Path(config.roms_dir) / system_name
    if known == "PCLauncher" or not folder.is_dir():
        return ""
    if config.rocketlauncher_dir:
        module = Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher"
        if (module / f"{system_name}.ini").is_file() or any((module / system_name).glob("*.ini")):
            return ""   # PCLauncher starts its games already
    # Where RocketLauncher looks: <name>.<type>, or that in a folder <name>.
    types = [e for e in get_rom_extensions(system_name) if e not in pc_types]
    roms = {}
    for entry in folder.iterdir():
        found = [entry] if entry.is_file() and entry.suffix.lower() in types else [
            entry / f"{entry.name}{ext}" for ext in types if (entry / f"{entry.name}{ext}").is_file()]
        roms.update((path.stem.lower(), path.name) for path in found)
    # Archives beside installed games don't make a ROM system: its wheel does,
    # with games that have an archive and no program.
    if roms and not known and any(path.suffix.lower() in pc_types for path in folder.rglob("*")):
        try:
            wheel = {name.lower() for name in load_database(system_name, config.databases_dir).games()}
        except Exception:  # noqa: BLE001 — no database yet
            wheel = set()
        programs = pc_types - {".ini"}

        def has_program(file: str) -> bool:
            own = folder / Path(file).stem
            return any((folder / f"{own.name}{ext}").is_file() for ext in programs) or any(
                path.suffix.lower() in programs for path in own.rglob("*"))

        roms = {name: file for name, file in roms.items() if name in wheel and not has_program(file)}
    return f"its folder holds ROM files, such as {min(roms.values())}." if roms else ""


def _propose_pc_titles(
    system_name: str,
    config: Config,
) -> list[tuple[Path, str]]:
    """Return ``(path, proposed_title)`` pairs for the system's ROM folder.

    Delegates to ``scan_roms`` so the same one-per-folder deduplication,
    web-URL filtering, and "Launch " shortcut filtering that apply to
    ``update-db`` also apply here.
    """
    from .audit import scan_roms

    roms = scan_roms(system_name, Path(config.roms_dir))
    return sorted(
        [(info.path, info.name) for info in roms.values()],
        key=lambda x: x[1].lower(),
    )


def _note_live_stale_inis(live_dir: Path, expected_stems: set, setup) -> None:
    """While staging, say which live PCLauncher INIs are for games no longer
    found: only the staged folder is cleaned, so these stay where they are."""
    stale = sorted(p.name for p in live_dir.glob("*.ini")
                   if p.stem not in expected_stems and not setup.keeps_ini(p)) if live_dir.is_dir() else []
    if stale:
        console.print(f"  [dim]· {len(stale)} INI(s) in {live_dir} are for games no longer "
                      f"found; staging leaves them there:[/dim]")
        for name in stale:
            console.print(f"    [dim]· {name}[/dim]")


def _dbname_sections(system_name: str, config: Config, titles) -> dict[str, str]:
    """``{title: database name}`` for the *titles* whose database name has characters
    Windows doesn't allow in a folder name ("Submachine Legacy" → "Submachine: Legacy").
    PCLauncher looks a game's section up by the exact database name."""
    from .rocketlauncher import _win_safe_stem

    try:
        names = load_database(system_name, config.databases_dir).games()
    except Exception:  # noqa: BLE001 — no database yet: the section takes the folder's name
        return {}
    return {_win_safe_stem(name): name for name in names
            if _win_safe_stem(name) != name and _win_safe_stem(name) in titles}


def _print_program_changes(titles: dict, sections: dict, folders) -> None:
    """Preview what --overwrite-pclauncher changes in the INIs that *titles* have."""
    from .rocketlauncher import _win_safe_stem, pclauncher_program_change

    for title in sorted(titles):
        ini = next((path for path in (folder / f"{_win_safe_stem(title)}.ini" for folder in folders if folder)
                    if path.exists()), None)
        if ini is None:
            continue
        try:
            change = pclauncher_program_change(ini, sections.get(title, title), titles[title], title)
        except OSError as exc:
            err_console.print(f"    [red]{escape(str(ini))} can't be read: {escape(str(exc))}[/red]")
            continue
        if change is None:
            console.print(f"    [dim]· {escape(title)}: stays as it is[/dim]")
        else:
            console.print(f"    [yellow]→[/yellow] {escape(title)}: {escape(change[0] or 'no program')} → "
                          f"{escape(change[1])}")


@cli.command("add-pc-system")
@click.argument("system_name", required=False, default="PC Games")
@click.option("--rename/--no-rename", "rename", default=True,
              help="Interactively confirm/edit derived titles before writing the DB.")
@click.option("--no-interactive", is_flag=True,
              help=("Auto-accept every proposed title without prompting. "
                    "Use from non-TTY contexts (GUI subprocesses, cron, "
                    "CI) — the interactive review path calls input() "
                    "and blocks on stdin otherwise."))
@click.option("--no-menu", is_flag=True, help="Skip the Main Menu upsert step.")
@click.option("--no-system-media", is_flag=True,
              help="Skip downloading wheel/background/video for the new system.")
@click.option("--no-db", is_flag=True, help="Skip building the per-system database.")
@click.option("--no-game-media", is_flag=True, help="Skip per-game media fetch.")
@click.option("--no-pclauncher", is_flag=True,
              help="Skip generating per-game PCLauncher INIs.")
@click.option("--overwrite-pclauncher", is_flag=True,
              help="Set the program and its folder again in existing PCLauncher INIs, "
                   "after a backup. Their other settings stay (default: leave them alone).")
@click.option("--remove-missing", is_flag=True,
              help="Also remove the games whose program is gone from the wheel, and "
                   "delete their PCLauncher INIs, after a backup (default: list them).")
@click.option("--pick-media", "pick_media", is_flag=True,
              help="Interactively preview & pick when a media slot has multiple candidates.")
@click.option("--source", default=None,
              type=click.Choice(["screenscraper", "thegamesdb"]),
              help="Use only this scraper (default: provider order from config).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit writes (default: dry-run preview).")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Stage the files in this folder instead of the live ones: "
                   "HyperSpin's (Databases, Media, Settings) at its top, "
                   "RocketLauncher's (Modules, Settings) under RocketLauncher\\.")
@click.option("--verbose", is_flag=True,
              help="Print each game's resolved executable path and per-step "
                   "status (new / existing / removed from DB; INI written / "
                   "skipped). Full paths, no truncation.")
def add_pc_system(system_name, rename, no_interactive, no_menu, no_system_media,
                  no_db, no_game_media, no_pclauncher, overwrite_pclauncher,
                  remove_missing, pick_media, source, apply_changes, output_dir, verbose):
    """Bootstrap a PC/Windows/Steam games system end-to-end.

    \b
    Equivalent to ``add-system`` with PC-friendly defaults baked in:
      • recursive directory scan (your install layout is preserved)
      • smart title extraction (parent folder for nested .exe; stem for .lnk/.url)
      • PCLauncher emulator wired through RocketLauncher
      • per-game PCLauncher INIs generated mapping each title → executable

    Run it again to add new games. Games already on the wheel stay. With
    --remove-missing, those whose program is gone are removed.

    \b
    Examples:
      spindoctor add-pc-system                                       # dry-run preview
      spindoctor add-pc-system --apply                               # commit
      spindoctor add-pc-system "Windows Games" --pick-media --apply
      spindoctor add-pc-system "Steam Games" --no-rename --no-pclauncher --apply
    """
    from .config import reset_override_cache

    _check_system_name(system_name)
    config = _checked_cfg()

    out_base = Path(output_dir) if output_dir else None
    # Staged RocketLauncher files get a folder of their own: both trees have
    # a Settings\<system>.ini, so sharing the top would mix them up.
    rl_out = out_base / "RocketLauncher" if out_base else None

    # The PC settings saved below replace the system's own: a ROM system would
    # from then on look for .exe files and launch through PCLauncher.
    not_pc = _why_not_a_pc_system(system_name, config)
    if not_pc:
        err_console.print(
            f"[red]{escape(system_name)} isn't a PC system:[/red] {escape(not_pc)} "
            f"To add new ROMs to its wheel, use "
            f"[cyan]update-db[/cyan] (GUI: New ROMs on Metadata & Media). "
            f"For PC games, use a system name of their own."
        )
        sys.exit(1)

    # 1. Stamp PC overrides ───────────────────────────────────────────────────
    if not apply_changes:
        console.print(
            "[yellow bold][DRY RUN][/yellow bold] No files will be written, "
            "and overrides will not be persisted. "
            "Re-run with [cyan]--apply[/cyan] to commit."
        )
    console.print(Panel(f" add-pc-system: {system_name} ", style="bold magenta"))
    if rl_out:
        console.print(f"[dim]Staging RocketLauncher's files under {rl_out}; "
                      f"nothing is written in the live RocketLauncher folder.[/dim]")
    console.print("[blue bold]0. PC system overrides[/blue bold]")
    if not apply_changes:
        merged = {**PC_DEFAULT_OVERRIDES, **config.system_overrides.get(system_name, {})}
        console.print(f"  [yellow]would write[/yellow] system_overrides[{system_name!r}]:")
        for k, v in merged.items():
            console.print(f"    [dim]{k}:[/dim] {v}")
        # Inject into the in-memory override cache so scan_roms picks up
        # recursive_scan/rom_extensions for the title-review step below,
        # even though nothing has been persisted yet in dry-run mode.
        from .config import get_system_overrides as _get_ovr
        _get_ovr()[system_name] = merged
    else:
        entry = _ensure_pc_overrides(config, system_name)
        reset_override_cache()
        console.print(f"  [green]+[/green] saved override for [cyan]{system_name}[/cyan]")
        for k, v in entry.items():
            console.print(f"    [dim]{k}:[/dim] {v}")

    # 2. Run the standard add-system flow.  We always pass --no-db and
    #    --no-game-media because PC systems need the title-review step to
    #    happen between scan and DB write, and per-game media fetch must
    #    follow the DB build (otherwise there are no game names to scrape).
    #    --verbose is ours only: add-system has no such option.
    inner = ["add-system", system_name, "--no-db", "--no-game-media"]
    if no_menu:
        inner.append("--no-menu")
    if no_system_media:
        inner.append("--no-system-media")
    if pick_media:
        inner.append("--pick-media")
    if apply_changes:
        inner.append("--apply")
    if output_dir:
        inner.extend(["--output-dir", str(output_dir)])
    if source:
        inner.extend(["--source", source])

    console.print(f"\n[dim]running:[/dim] spindoctor {' '.join(inner)}")
    try:
        cli.main(args=inner, standalone_mode=False, prog_name="spindoctor")
    except SystemExit as exc:
        if exc.code:
            raise

    if no_db:
        console.print("[dim]4. Games database — skipped.[/dim]")
        if not no_pclauncher:
            console.print(
                "[yellow]Skipping PCLauncher INI generation because --no-db was passed.[/yellow]"
            )
        return

    # 3. Title review + DB build ─────────────────────────────────────────────
    console.print("\n[blue bold]4. Title review + games database[/blue bold]")
    proposals = _propose_pc_titles(system_name, config)
    if not proposals:
        rom_dir = Path(config.roms_dir) / system_name
        console.print(
            f"  [yellow]No game files found under {rom_dir} — drop installs/shortcuts in and run this "
            "again (GUI: Scan and add new games). That also writes the RocketLauncher settings the "
            "system needs to start its games.[/yellow]"
        )
        return

    if rename and apply_changes:
        from .pc_titles import review_titles
        title_to_path = review_titles(
            system_name, proposals,
            interactive=not no_interactive,
        )
    elif rename and no_interactive:
        # The titles --apply would take: each proposal, or the name (or skip)
        # an earlier review saved.  Non-interactive review only reads its cache.
        from .pc_titles import review_titles
        title_to_path = review_titles(system_name, proposals, interactive=False)
        _skipped = len(proposals) - len(title_to_path)
        console.print(
            f"  [yellow]would accept {len(title_to_path)} title(s) without asking "
            f"(--no-interactive)[/yellow]"
            + (f" [dim]({_skipped} skipped in an earlier review)[/dim]" if _skipped else "")
        )
    elif rename:
        console.print(
            f"  [yellow]would review {len(proposals)} title(s) interactively[/yellow]"
        )
        title_to_path = {p: t for p, t in proposals}
    else:
        # No interactive review — accept proposed titles, drop duplicates.
        title_to_path = {}
        seen_titles: set[str] = set()
        for path, proposed in proposals:
            if proposed in seen_titles:
                continue
            seen_titles.add(proposed)
            title_to_path[path] = proposed

    # Invert {path: title} → {title: path} for DB + INI writes.
    by_title: dict[str, Path] = {}
    for path, title in title_to_path.items():
        by_title.setdefault(title, path)

    if not by_title:
        console.print("  [yellow]No titles accepted — nothing to write.[/yellow]")
        return

    # A game on the wheel that isn't among the folders found is gone only when its
    # program is: see PcSetup.
    from .pc_setup import PcSetup
    setup = PcSetup(system_name, config)
    try:
        wheel_games = set(load_database(system_name, config.databases_dir).games())
    except Exception:  # noqa: BLE001 — no database yet
        wheel_games = set()
    for title in sorted(t for t in by_title if t not in wheel_games and config.is_ignored(t, system_name)):
        console.print(f"  [dim]· {escape(title)}: on the ignore list, left out[/dim]")
        del by_title[title]
    for title, game in sorted(setup.in_use(by_title, wheel_games).items()):
        console.print(f"  [dim]· {escape(title)}: not a new game, {escape(game)} uses its folder[/dim]")
        del by_title[title]
    kept_games = {g for g in wheel_games - set(by_title) if setup.keeps(g)}
    gone_titles = sorted(wheel_games - set(by_title) - kept_games)
    stale_titles = gone_titles if remove_missing else []

    console.print(f"  [green]+[/green] {len(by_title)} title(s) accepted")
    if kept_games:
        console.print(f"  [dim]· kept {len(kept_games)} game(s) with no folder of their own: "
                      f"RocketLauncher can start them[/dim]")
    if gone_titles and not remove_missing:
        console.print(f"  [yellow]![/yellow] {len(gone_titles)} game(s) on the wheel have no program any more. "
                      "They stay; --remove-missing removes them:")
        for title in gone_titles:
            console.print(f"    [dim]· {escape(title)}[/dim]")
    _warn_zero_names(system_name, by_title)
    # A title whose <game> entry is commented out stays hidden, as in update-db.
    hidden_titles = set(_commented_out_in(config, system_name, by_title))

    # Verbose: resolve executables + diff against current DB before any writes.
    if verbose:
        from .rocketlauncher import _resolve_pclauncher_exe as _vb_resolve
        _vb_resolved: dict[str, Path] = {
            t: _vb_resolve(by_title[t], t) for t in by_title
        }
        for title in sorted(by_title):
            if title in wheel_games:
                console.print(f"  [dim]existing[/dim]  [bold]{title}[/bold]")
            elif title in hidden_titles:
                console.print(f"  [dim]hidden[/dim]    [bold]{title}[/bold]")
            else:
                console.print(f"  [green]new[/green]      [bold]{title}[/bold]")
            console.print(f"           {_vb_resolved[title]}")
        if stale_titles:
            console.print(
                f"\n  [yellow]! {len(stale_titles)} stale title(s) in DB not found in ROM scan "
                f"(will be removed):[/yellow]"
            )
            for t in stale_titles:
                console.print(f"    [dim]{t}[/dim]")
        console.print()

    if not apply_changes:
        if not verbose:
            _dry_new = sorted(set(by_title) - wheel_games - hidden_titles)
            for t in _dry_new:
                console.print(f"  [yellow]would add:[/yellow] {t}")
            for t in stale_titles:
                console.print(f"  [yellow]would remove (stale):[/yellow] {t}")
            if not _dry_new and not stale_titles:
                console.print("  [yellow]database already in sync with titles[/yellow]")
    else:
        from .audit import build_stub_entry

        db = load_database(system_name, config.databases_dir)
        new_titles: list[str] = []
        for title in sorted(by_title):
            if title in wheel_games or title in hidden_titles:
                continue
            stub = build_stub_entry(
                title,
                strip_variants=config.strip_variant_tags_in_display_name,
                keep_case=True,
            )
            db.upsert_game(stub)
            new_titles.append(title)
        for title in stale_titles:
            db.remove_game(title)
        if new_titles or stale_titles:
            saved = _save_system_db(db, config, system_name, out_base)
            if new_titles:
                console.print(f"  [green]+[/green] {len(new_titles)} stub(s) added")
                if verbose:
                    for title in new_titles:
                        console.print(f"    [green]→[/green] [bold]{title}[/bold]")
            for title in stale_titles:
                console.print(f"  [red]-[/red] removed stale: {title}")
            console.print(f"  [green]→[/green] saved {saved}")
        else:
            console.print("  [green]Database already in sync with titles.[/green]")
    _note_commented_out(hidden_titles)

    # 4. PCLauncher per-game INIs ─────────────────────────────────────────────
    settings_fit = setup.settings_fit(wheel_games | set(by_title))   # before any INI is written
    if no_pclauncher:
        console.print("[dim]6. PCLauncher INIs — skipped.[/dim]")
    else:
        console.print("\n[blue bold]6. PCLauncher per-game INIs[/blue bold]")
        shared_titles = {t for t in by_title if setup.only_shared(t)}
        if shared_titles:
            console.print(f"  [dim]· {len(shared_titles)} game(s) are set up in the wheel's shared "
                          f"{escape(system_name)}.ini: no INI of their own needed[/dim]")
        if not apply_changes:
            if config.rocketlauncher_dir:
                from .rocketlauncher import _win_safe_stem as _ini_safe
                _live_ini_dir = (
                    Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher" / system_name
                )
                _ini_dir = (rl_out / "Modules" / "PCLauncher" / system_name
                            if rl_out else _live_ini_dir)
                _expected_stems = {_ini_safe(_t) for _t in by_title}
                _would_write = []
                _would_skip = []
                for _t in sorted(set(by_title) - shared_titles):
                    _ini = _ini_dir / f"{_ini_safe(_t)}.ini"
                    # Staged, an INI the live folder has is kept too (as --apply does).
                    if (_ini.exists() or (_live_ini_dir / _ini.name).exists()) \
                            and not overwrite_pclauncher:
                        _would_skip.append((_t, _ini))
                    else:
                        _would_write.append((_t, _ini))
                _would_delete_ini = sorted(
                    _p for _p in _ini_dir.glob("*.ini")
                    if _p.stem not in _expected_stems and not setup.keeps_ini(_p)
                ) if remove_missing and _ini_dir.exists() else []
                # The same counts as --apply's "wrote N" / "kept N existing";
                # --verbose adds the games.
                if _would_write:
                    console.print(
                        f"  [yellow]would write {len(_would_write)} INI(s) "
                        f"under {_ini_dir}[/yellow]"
                    )
                    if verbose:
                        for _t, _ini in _would_write:
                            console.print(f"    [green]→[/green] [bold]{_t}[/bold]")
                            console.print(f"      {_ini}")
                    if overwrite_pclauncher:
                        console.print("  [dim]In an INI that is there, only Application and WorkingFolder "
                                      "change, after a backup:[/dim]")
                        _print_program_changes(
                            {_t: by_title[_t] for _t, _ini in _would_write},
                            _dbname_sections(system_name, config, by_title), (_ini_dir, _live_ini_dir))
                if _would_skip:
                    console.print(
                        f"  [dim]· would keep {len(_would_skip)} existing INI(s) "
                        f"(pass --overwrite-pclauncher to set their program again)[/dim]"
                    )
                    if verbose:
                        for _t, _ini in _would_skip:
                            console.print(f"    [dim]· {_t}[/dim]")
                if _would_delete_ini:
                    console.print(
                        f"  [yellow]would delete {len(_would_delete_ini)} stale INI(s):[/yellow]"
                    )
                    for _p in _would_delete_ini:
                        console.print(f"    [red]✕[/red] {_p}")
                if rl_out:
                    _note_live_stale_inis(_live_ini_dir, _expected_stems, setup)
            else:
                console.print(
                    f"  [yellow]would write {len(by_title)} INI(s)[/yellow]"
                )
        else:
            from .rocketlauncher import _win_safe_stem, generate_pclauncher_inis
            _add_title_to_section = _dbname_sections(system_name, config, by_title)
            _ini_problems: list[str] = []
            try:
                _live_module_dir = (
                    Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher" / system_name
                    if rl_out and config.rocketlauncher_dir else None
                )
                module_dir, written, skipped = generate_pclauncher_inis(
                    system_name, {t: p for t, p in by_title.items() if t not in shared_titles},
                    config, rl_out,
                    overwrite=overwrite_pclauncher,
                    title_to_section=_add_title_to_section or None,
                    keep_dir=_live_module_dir,
                    backup=lambda ini: _generate_config_backup(ini, config),
                    problems=_ini_problems,
                )
            except ValueError as e:
                err_console.print(f"  [red]{e}[/red]")
            else:
                console.print(f"  [green]+[/green] wrote {len(written)} INI(s) → {module_dir}")
                if verbose:
                    for _p in sorted(written):
                        console.print(f"    [green]→[/green] {_p}")
                if skipped:
                    console.print(
                        f"  [dim]· kept {len(skipped)} existing INI(s) "
                        + ("as they are[/dim]" if overwrite_pclauncher
                           else "(pass --overwrite-pclauncher to set their program again)[/dim]")
                    )
                    if verbose:
                        for _p in sorted(skipped):
                            console.print(f"    [dim]· {_p}[/dim]")
                for _line in _ini_problems:
                    err_console.print(f"  [red]could not write {escape(_line)}[/red]")
                    _mark_failed()
                # Delete INIs for games that are no longer in the ROM scan.
                _expected_ini_stems = {_win_safe_stem(t) for t in by_title}
                _stale_inis = sorted(
                    p for p in module_dir.glob("*.ini")
                    if p.stem not in _expected_ini_stems and not setup.keeps_ini(p)
                ) if remove_missing else []
                for _stale_ini in _stale_inis:
                    try:
                        if rl_out is None:
                            _generate_config_backup(_stale_ini, config)
                        _stale_ini.unlink()
                        console.print(f"  [red]-[/red] deleted stale INI: {_stale_ini.name}")
                    except OSError as _e:
                        err_console.print(f"  [red]could not delete {_stale_ini}: {_e}[/red]")
                        _mark_failed()
                if _live_module_dir is not None:
                    _note_live_stale_inis(_live_module_dir, _expected_ini_stems, setup)

    # 5. RocketLauncher system settings ─────────────────────────────────────
    if not no_pclauncher:
        _live_rl = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
        _rl_dir = rl_out or _live_rl
        if _rl_dir:
            _folder_ini = _rl_dir / "Settings" / system_name / "Emulators.ini"
            _flat_ini = _rl_dir / "Settings" / f"{system_name}.ini"
            console.print("\n[blue bold]7. RocketLauncher system settings[/blue bold]")
            if settings_fit:
                console.print("  [dim]· kept: they already start this wheel's games[/dim]")
            elif not apply_changes:
                console.print(f"  [yellow]would write[/yellow] {_folder_ini}")
                console.print(f"  [yellow]would write[/yellow] {_flat_ini}")
                console.print(
                    f"    [dim]Default_Emulator=PCLauncher, "
                    f"Rom_Path=…\\Modules\\PCLauncher\\{system_name}, "
                    f"Rom_Extension=ini[/dim]"
                )
            else:
                from .rocketlauncher import generate_synthetic_system_ini as _gen_rl_sys_ini

                def _backup_rl_settings(ini: Path) -> None:
                    if not rl_out:
                        console.print(f"  [dim]↳ Backed up previous: {_generate_config_backup(ini, config)}[/dim]")

                try:
                    # Rom_Path names the live PCLauncher folder, where staged
                    # INIs end up once copied in.
                    _gen_rl_sys_ini(system_name, _rl_dir, rom_path_root=_live_rl, backup=_backup_rl_settings)
                    console.print(f"  [green]+[/green] wrote {_folder_ini}")
                    console.print(f"  [green]+[/green] wrote {_flat_ini}")
                except Exception as _e:  # noqa: BLE001
                    err_console.print(
                        f"  [red]could not write RL settings: {_e}[/red]"
                    )

    # 6. Per-game media ──────────────────────────────────────────────────────
    if no_game_media:
        return
    console.print("\n[blue bold]8. Per-game media[/blue bold]")
    extra = ["--system", system_name]
    if pick_media:
        extra.append("--pick-media")
    if no_interactive:
        extra.append("--auto-best")
    if apply_changes:
        extra.append("--apply")
    if output_dir:
        extra.extend(["--output-dir", str(output_dir)])
    if source:
        extra.extend(["--source", source])
    console.print(f"  [dim]running:[/dim] spindoctor fetch-media {' '.join(extra)}")
    try:
        cli.main(args=["fetch-media", *extra], standalone_mode=False, prog_name="spindoctor")
    except SystemExit as exc:
        if exc.code:
            raise


@cli.command("pc-rename")
@click.argument("system_name")
@click.option("--no-pclauncher", is_flag=True,
              help="Skip regenerating PCLauncher INIs after rename.")
@click.option("--overwrite-pclauncher", is_flag=True,
              help="Also set the program again in the PCLauncher INIs whose program is "
                   "gone, after a backup. Their other settings stay.")
@click.option("--no-interactive", is_flag=True,
              help=("Auto-accept the proposed title for every game without "
                    "prompting. Use from non-TTY contexts (GUI, cron, CI)."))
@click.option("--apply", "apply_changes", is_flag=True,
              help="Actually write the PCLauncher INIs. Without this flag "
                   "the title review still runs but the INI write is a "
                   "preview only.")
@click.option("--verbose", is_flag=True,
              help="Print each title, its executable path, and whether the "
                   "PCLauncher INI is new or already exists.")
def pc_rename(system_name, no_pclauncher, overwrite_pclauncher, no_interactive,
              apply_changes, verbose):
    """Scan for new/changed games in an existing PC system and refresh PCLauncher INIs.

    \b
    Use this after dropping new .exe/.lnk files into <roms_dir>/<SYSTEM>/.
    Picks up newly-added installs, updates ~/.spindoctor/pc_titles_cache/,
    and (optionally) writes per-game PCLauncher INIs for any new entries.
    Existing INIs are left alone unless --overwrite-pclauncher is passed.
    The INI write is dry-run by default — re-run with --apply to commit.
    """
    config = _checked_cfg()
    proposals = _propose_pc_titles(system_name, config)
    if not proposals:
        rom_dir = Path(config.roms_dir) / system_name
        console.print(f"[yellow]No game files found under {rom_dir}.[/yellow]")
        return

    from .pc_titles import review_titles
    title_to_path = review_titles(
        system_name, proposals, interactive=not no_interactive,
    )

    by_title: dict[str, Path] = {}
    for path, title in title_to_path.items():
        by_title.setdefault(title, path)

    module_dir = (
        Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher" / system_name
        if config.rocketlauncher_dir else None
    )

    from .rocketlauncher import (
        _resolve_pclauncher_exe,
        _win_safe_stem,
        read_pclauncher_ini_application_path,
    )
    title_to_section = _dbname_sections(system_name, config, by_title)

    # Resolve the expected Application= for each title.  When the "rom" RL
    # found by extension-matching is not an .exe (e.g. webcache.zip from a
    # GOG install), _resolve_pclauncher_exe looks for the real executable in
    # the same directory.  This keeps stale detection aligned with what
    # generate_pclauncher_inis will actually write.
    resolved_exe: dict[str, Path] = {
        title: _resolve_pclauncher_exe(by_title[title], title)
        for title in by_title
    }

    # Classify each title: current (RocketLauncher can start it: the program in
    # its INI, or in the wheel's shared INI, is there), new (no INI) or stale
    # (the INI's program is gone — e.g. after a drive migration or file rename).
    # An INI that names another program than SpinDoctor would pick isn't stale:
    # someone chose that program, and the pick can be a Config.exe.
    from .pc_setup import STARTS, PcSetup
    setup = PcSetup(system_name, config)
    new_titles: list[str] = []
    stale_titles: list[str] = []
    current_titles: list[str] = []
    on_disk_paths: dict[str, str] = {}
    for title in sorted(by_title):
        stem = _win_safe_stem(title)
        ini = module_dir / f"{stem}.ini" if module_dir else None
        section = title_to_section.get(title, title)
        if ini is None or not ini.exists():
            (current_titles if setup.only_shared(section) else new_titles).append(title)
        else:
            on_disk = read_pclauncher_ini_application_path(ini, section_name=section)
            on_disk_paths[title] = on_disk
            if setup.state(section) == STARTS or on_disk.lower() == str(resolved_exe[title]).lower():
                current_titles.append(title)
            else:
                stale_titles.append(title)
    new_titles_set = set(new_titles)
    stale_titles_set = set(stale_titles)

    if verbose and by_title:
        # Plain print (no Rich Table) so long paths are never truncated or
        # wrapped by terminal-width column fitting.
        for title in sorted(by_title):
            exe = resolved_exe[title]
            if title in new_titles_set:
                console.print(f"  [green]new[/green]  [bold]{title}[/bold]")
                console.print(f"       {exe}")
            elif title in stale_titles_set:
                on_disk = on_disk_paths[title]
                console.print(f"  [red]stale[/red]  [bold]{title}[/bold]")
                console.print(f"       Resolved : {exe}")
                console.print(f"       INI has  : {on_disk}")
            else:
                console.print(f"  [dim]ok[/dim]     [bold]{title}[/bold]")
                console.print(f"         {on_disk_paths.get(title) or f'set up in {system_name}.ini'}")
        console.print()

    summary_parts = []
    if new_titles:
        summary_parts.append(f"[green]{len(new_titles)} new[/green]")
    if stale_titles:
        summary_parts.append(f"[red]{len(stale_titles)} stale[/red]")
    if current_titles:
        summary_parts.append(f"[dim]{len(current_titles)} current[/dim]")
    summary = ", ".join(summary_parts) if summary_parts else "0"
    console.print(f"\n[green]+[/green] {len(by_title)} title(s) confirmed ({summary}).")
    if stale_titles:
        console.print(
            f"[red]![/red] {len(stale_titles)} INI(s) have a stale path "
            f"(drive change or file rename). "
            f"Pass --overwrite-pclauncher to fix them."
        )

    if not no_pclauncher and by_title:
        # Without --overwrite-pclauncher only new INIs are written;
        # stale ones are skipped (their existing file is kept as-is).
        would_write = new_titles if not overwrite_pclauncher else new_titles + stale_titles
        would_skip = stale_titles if not overwrite_pclauncher else []
        if not apply_changes:
            if would_write:
                parts = []
                if new_titles:
                    parts.append(f"{len(new_titles)} new")
                if overwrite_pclauncher and stale_titles:
                    parts.append(f"{len(stale_titles)} stale")
                console.print(
                    f"[yellow]Would write {len(would_write)} PCLauncher INI(s) "
                    f"({', '.join(parts)}) under {module_dir}[/yellow]"
                )
                if overwrite_pclauncher and stale_titles:
                    console.print("  [dim]In an INI that is there, only Application and WorkingFolder "
                                  "change, after a backup:[/dim]")
                    _print_program_changes({t: by_title[t] for t in stale_titles}, title_to_section, (module_dir,))
            else:
                console.print(
                    f"[dim]All INI(s) are {'current' if not stale_titles else 'current or stale'} "
                    f"— nothing to write.[/dim]"
                )
            if would_skip:
                console.print(
                    f"[red]![/red] {len(would_skip)} stale INI(s) will be kept as-is. "
                    f"Pass --overwrite-pclauncher to fix stale paths."
                )
            console.print("[dim]Dry-run — re-run with --apply to commit.[/dim]")
            return
        from .rocketlauncher import generate_pclauncher_inis
        problems: list[str] = []
        try:
            module_dir, written, _skipped = generate_pclauncher_inis(
                system_name, {t: by_title[t] for t in would_write}, config,
                overwrite=overwrite_pclauncher,
                title_to_section=title_to_section or None,
                backup=lambda ini: _generate_config_backup(ini, config),
                problems=problems,
            )
        except ValueError as e:
            err_console.print(f"[red]{e}[/red]")
            _mark_failed()
        else:
            console.print(f"[green]+[/green] wrote {len(written)} INI(s) → {module_dir}")
            for line in problems:
                err_console.print(f"[red]could not write {escape(line)}[/red]")
                _mark_failed()
            if current_titles:
                console.print(f"[dim]· {len(current_titles)} game(s) already start: kept as they are[/dim]")
            if would_skip:
                console.print(
                    f"[dim]· kept {len(would_skip)} stale INI(s) "
                    f"(pass --overwrite-pclauncher to fix their program)[/dim]"
                )


# ─── pc-fix-exe ───────────────────────────────────────────────────────────────

@cli.command("pc-fix-exe")
@click.argument("system_name")
@click.argument("game")
@click.option("--exe", "exe_path", default=None, type=click.Path(),
              help="Path to the executable to set as Application= "
                   "(auto-detected from the game folder if omitted).")
@click.option("--list-candidates", is_flag=True,
              help="Print detected .exe candidates as a JSON array and exit "
                   "(recommended candidates listed first). Used by the GUI.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the updated INI (default: preview only).")
def pc_fix_exe(system_name, game, exe_path, list_candidates, apply_changes):
    """Fix the Application= path in a per-game PCLauncher INI.

    Use this when a game launches the wrong executable — e.g. an uninstaller,
    setup helper, or cache file was picked up instead of the real .exe.

    Only Application= and WorkingFolder= change, after a backup of the INI.
    Without --apply the command shows a preview of the change.

    \b
    Examples:
      spindoctor pc-fix-exe "PC GAMES" "ElecHead"           # preview auto-detect
      spindoctor pc-fix-exe "PC GAMES" "ElecHead" --apply   # auto-detect and fix
      spindoctor pc-fix-exe "PC GAMES" "ElecHead" \\
          --exe "J:\\\\Games\\\\PC Games\\\\ElecHead\\\\ElecHead.exe" --apply
    """
    import json as _json
    from .rocketlauncher import (
        _pick_best_exe,
        _pclauncher_ini_text,
        _win_safe_stem,
        _read_windows_text_with_encoding,
        list_exe_candidates,
        read_pclauncher_section,
        rewrite_pclauncher_application,
    )

    config = _checked_cfg()

    from .pc_setup import PcSetup
    setup = PcSetup(system_name, config)
    game_dir = setup.game_folder(game) or Path(config.roms_dir) / system_name / game

    if list_candidates:
        paths = [str(p) for p in list_exe_candidates(game_dir, game)]
        # Not through the console, which would read a folder like [bold] as markup.
        click.echo(_json.dumps(paths))
        return

    through_pclauncher = setup.uses_pclauncher(game)
    why_not = (_why_not_a_pc_system(system_name, config) if through_pclauncher is None
               else "" if through_pclauncher else
               f"RocketLauncher starts {game} with {setup.emulator(game)}.")
    if why_not:
        err_console.print(
            f"[red]{escape(system_name)} / {escape(game)} isn't started by PCLauncher:[/red] {escape(why_not)} "
            "Only games that PCLauncher starts can be fixed here. Nothing was changed.")
        raise SystemExit(1)

    # ── determine new exe ─────────────────────────────────────────────────────
    if exe_path:
        new_exe = Path(exe_path)
    else:
        if not game_dir.is_dir():
            console.print(
                f"[red]Game folder not found:[/red] {escape(str(game_dir))}\n"
                "Use [cyan]--exe[/cyan] (GUI: Browse) to pick the program yourself, "
                "or check that roms_dir / system_name / game matches your layout."
            )
            raise SystemExit(1)
        new_exe = _pick_best_exe(game_dir, game)
        if new_exe is None:
            console.print(
                f"[red]No suitable .exe found in:[/red] {escape(str(game_dir))}\n"
                "Use [cyan]--exe[/cyan] (GUI: Browse) to pick the program yourself."
            )
            raise SystemExit(1)

    # ── locate INI ────────────────────────────────────────────────────────────
    rl_base = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    if not rl_base:
        console.print("[red]rocketlauncher_dir not configured.[/red]")
        raise SystemExit(1)

    # A relative path is relative to RocketLauncher's folder, as PCLauncher reads it.
    from .rl_rom_paths import _resolve_rom_path
    _program = _resolve_rom_path(str(new_exe), rl_base)
    if _program is None or not _program.is_file():
        err_console.print(
            f"[red]There is no such program:[/red] {escape(str(new_exe))}\n"
            "Nothing was changed. Check the path, and that its drive is connected."
        )
        raise SystemExit(1)

    # A game renamed on the wheel keeps its install folder: fix that game, not
    # one with the folder's name.
    try:
        _wheel = load_database(system_name, config.databases_dir).games()
        _user = setup.in_use({game: game_dir / "_"}, _wheel).get(game)
    except Exception:  # noqa: BLE001 — no database yet
        _user = None
    if _user:
        console.print(f"[dim]{escape(game)} is the folder of {escape(_user)}: fixing that game.[/dim]")
        game = _user

    stem = _win_safe_stem(game)
    # Standard PC systems (added via add-pc-system) use per-game INIs under
    # Modules/PCLauncher/<System>/<game>.ini — that is what PCLauncher reads.
    # Taito Type X / NESiCAxLive collect all games in a single system-level
    # Modules/PCLauncher/<System>.ini and have no per-game subfolder.
    # Per-game INI wins when it exists; system-level is the fallback.
    # When neither exists, default to per-game so new entries land correctly.
    _system_ini = rl_base / "Modules" / "PCLauncher" / f"{system_name}.ini"
    _per_game_ini = rl_base / "Modules" / "PCLauncher" / system_name / f"{stem}.ini"
    if _per_game_ini.exists():
        ini_path = _per_game_ini
    elif _system_ini.exists():
        ini_path = _system_ini
    else:
        ini_path = _per_game_ini

    # Resolve section name — may differ from *game* when the title contains
    # Windows-invalid characters (e.g. "Submachine: Legacy" → stem "Submachine Legacy").
    section = game
    try:
        db = load_database(system_name, config.databases_dir)
        if game in db.games():
            section = game
        else:
            for dbname in db.games().keys():
                if _win_safe_stem(dbname) == stem:
                    section = dbname
                    break
    except Exception:  # noqa: BLE001
        pass

    # ── preview ───────────────────────────────────────────────────────────────
    console.print(Panel(
        f" pc-fix-exe: [cyan]{system_name}[/cyan] / [cyan]{game}[/cyan] ",
        style="bold magenta",
    ))
    # Accumulate actionable warnings to repeat at the bottom.
    trailing_warnings: list[str] = []

    current = None
    if ini_path.exists():
        _keys = read_pclauncher_section(_read_windows_text_with_encoding(ini_path)[0], section)
        current = (_keys or {}).get("application")
        if current:
            console.print(f"  Current  Application= [dim]{current}[/dim]")
            # Warn when auto-detect picked a .exe but the existing launcher is
            # a .ahk or .bat (common for Taito Type X / NESiCAxLive systems).
            if not exe_path and Path(current).suffix.lower() in (".ahk", ".bat"):
                warn = (
                    f"  [yellow]Warning:[/yellow] auto-detected "
                    f"[green]{new_exe.name}[/green] but the current "
                    f"Application= is a [cyan]{Path(current).suffix}[/cyan] script.\n"
                    "  Use [cyan]--exe[/cyan] to specify the correct launcher "
                    f'(e.g. [cyan]--exe "{current}"[/cyan]).'
                )
                console.print(warn)
                trailing_warnings.append(warn)
        elif _keys is not None:
            console.print(f"  [yellow]{escape(f'[{section}]')} has no program in {escape(str(ini_path))}: "
                          "Application= will be added[/yellow]")
        else:
            console.print(f"  [yellow]Section {escape(f'[{section}]')} not found in {escape(str(ini_path))}: "
                          "it will be added[/yellow]")
    else:
        console.print(f"  [yellow]INI not found — will create:[/yellow] {ini_path}")

    console.print(f"  Proposed Application= [green]{new_exe}[/green]")

    if not apply_changes:
        console.print(
            "\n[yellow bold][DRY RUN][/yellow bold] "
            "Re-run with [cyan]--apply[/cyan] to write changes."
        )
        if trailing_warnings:
            console.print(
                "\n[bold yellow]─── Actionable items ───────────────────────────────[/bold yellow]"
            )
            for w in trailing_warnings:
                console.print(w)
        return

    # ── write ─────────────────────────────────────────────────────────────────
    if not ini_path.exists():
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        ini_path.write_text(_pclauncher_ini_text(section, new_exe), encoding="utf-8")
        console.print(f"  [green]+[/green] created {ini_path}")
    else:
        def _backup(ini: Path) -> None:
            console.print(f"  [dim]↳ Backed up previous: {escape(str(_generate_config_backup(ini, config)))}[/dim]")

        changed = rewrite_pclauncher_application(ini_path, section, new_exe, _backup)
        if changed:
            console.print(f"  [green]✓[/green] updated Application= in {ini_path}")
        else:
            console.print(
                "  [dim]no change needed — Application= is already correct[/dim]"
            )

    if trailing_warnings:
        console.print(
            "\n[bold yellow]─── Actionable items ───────────────────────────────[/bold yellow]"
        )
        for w in trailing_warnings:
            console.print(w)


# ─── pc-set ───────────────────────────────────────────────────────────────────

def _pc_program_folder(application: str) -> Optional[str]:
    """The folder of a PCLauncher ``Application`` that names a program file.

    None for a URL, a Steam link (PCLauncher takes any value starting "ste"
    for one) or a bare file name.
    """
    from pathlib import PureWindowsPath

    value = application.strip().strip('"').strip()
    if not value or "://" in value or value.lower().startswith(("http", "ste")):
        return None
    windows = "\\" in value or re.match(r"^[A-Za-z]:", value)
    parent = str((PureWindowsPath(value) if windows else Path(value)).parent)
    return None if parent in ("", ".") else parent


def _pc_program_name(application: str) -> str:
    from pathlib import PureWindowsPath

    value = application.strip().strip('"').strip()
    return (PureWindowsPath(value) if "\\" in value else Path(value)).name


def _pc_set_warnings(section: dict) -> list[str]:
    """What would keep PCLauncher from using a game's section as meant.

    *section* is the game's section after the change, keys in lower case.
    """
    from .rocketlauncher import pclauncher_exit_method

    out: list[str] = []
    app = (section.get("application") or "").strip()
    if not app and not (section.get("steamid") or "").strip():
        out.append("no Application (or SteamID): PCLauncher has no program to start for this game")
    method = (section.get("exitmethod") or "").strip()
    default = "so PCLauncher closes the first window the program opened instead"
    if method:
        canon = pclauncher_exit_method(method)
        if canon is None:
            out.append(f"ExitMethod {method!r} isn't one PCLauncher knows, {default}")
        elif canon.endswith("AppWaitExe") and not (section.get("appwaitexe") or "").strip():
            out.append(f"ExitMethod {canon} needs AppWaitExe, {default}")
        elif canon == "WinClose Application" and not (section.get("fadetitle") or "").strip():
            out.append(f"ExitMethod {canon} needs FadeTitle, {default}")
    folder = _pc_program_folder(app) if app else None
    work = (section.get("workingfolder") or "").strip().strip('"')

    def _norm(p: str) -> str:
        return p.replace("/", "\\").rstrip("\\").lower()

    if folder and work and _norm(folder) != _norm(work):
        name = _pc_program_name(app)
        if (Path(work) / name).is_file():
            out.append(f"WorkingFolder holds its own {name}: RocketLauncher starts that copy, "
                       f"not {app}")
        else:
            out.append(f"WorkingFolder doesn't hold {name}: RocketLauncher starts the program by its "
                       "file name from WorkingFolder, so the game would stop at AutoHotkey's "
                       "\"Failed attempt to launch program or document\"")
    return out


def _read_pc_set_csv(path: Path, problems: list) -> list:
    """``[(line, game, {PCLauncher key: value})]`` from a pc-set CSV.

    The first line names the columns: ``game`` and PCLauncher keys.  Empty
    cells are left out, so they leave the key as it is.  Comma, tab or
    semicolon separated; UTF-8 (with or without BOM), else Windows-1252.
    """
    from .rocketlauncher import pclauncher_key

    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    lines = text.splitlines(keepends=True)
    first = lines[0] if lines else ""
    delimiter = ","
    if "," not in first:
        delimiter = "\t" if "\t" in first else (";" if ";" in first else ",")
    reader = csv.reader(lines, delimiter=delimiter)
    header = [h.strip() for h in next(reader, [])]
    game_col = next((i for i, h in enumerate(header) if h.lower() == "game"), None)
    if game_col is None:
        problems.append(f"{path.name}: the first line has no 'game' column")
        return []
    columns: dict[int, str] = {}
    for i, name in enumerate(header):
        if i == game_col or not name:
            continue
        key = pclauncher_key(name)
        if key is None:
            problems.append(f"{path.name}: column {name!r} isn't a PCLauncher key")
        elif key in columns.values():
            problems.append(f"{path.name}: column {key} is there twice")
        else:
            columns[i] = key
    if not columns and not problems:
        problems.append(f"{path.name}: the first line names no PCLauncher key beside 'game'")
    rows: list = []
    for row in reader:
        line = reader.line_num
        if not any(cell.strip() for cell in row):
            continue
        if any(cell.strip() for i, cell in enumerate(row)
               if i != game_col and i not in columns):
            problems.append(f"{path.name} line {line}: a value under a column with no key name")
        game = row[game_col].strip() if game_col < len(row) else ""
        if not game:
            problems.append(f"{path.name} line {line}: no game name")
            continue
        values = {key: row[i].strip() for i, key in columns.items()
                  if i < len(row) and row[i].strip()}
        if values:
            rows.append((line, game, values))
    return rows


@cli.command("pc-set")
@click.argument("system_name")
@click.argument("game", required=False)
@click.option("--set", "settings", multiple=True, metavar="KEY=VALUE",
              help="A PCLauncher key for GAME, e.g. \"ExitMethod=Process Close Application\" "
                   "(repeatable). KEY= with nothing after it takes the key out.")
@click.option("--from-csv", "csv_file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="A CSV whose first line names a 'game' column and one column per PCLauncher "
                   "key. An empty cell leaves that key as it is.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the INIs (default: preview only).")
@click.option("--output-dir", type=click.Path(file_okay=False), default=None,
              help="Write the changed INIs under this folder (Modules\\PCLauncher\\...), "
                   "starting from the copy already there, else the live INI.")
def pc_set(system_name, game, settings, csv_file, apply_changes, output_dir):
    """Set PCLauncher keys (Parameters, ExitMethod, …) in games' launch INIs.

    \b
    PCLauncher reads each game's Application, Parameters, WorkingFolder,
    ExitMethod, AppWaitExe, FadeTitle and its other keys from the game's
    [<name>] section: Modules\\PCLauncher\\<System>\\<game>.ini (or
    Modules\\PCLauncher\\<System>.ini).  A key there changes in its line, a
    new one goes at the end of the section, and the rest of the file stays
    as it is.  Setting Application also sets WorkingFolder to the program's
    folder, unless you set WorkingFolder too.  A game that is neither on
    the wheel nor in an INI is skipped (exit code 1).

    \b
    Examples:
      spindoctor pc-set Doom "Doom II" --set "Parameters=-iwad DOOM2.WAD -file mod.wad"
      spindoctor pc-set Doom "Doom II" --set "ExitMethod=Process Close Application" --apply
      spindoctor pc-set Doom "Doom II" --set FadeTitle=          # take FadeTitle out
      spindoctor pc-set Doom --from-csv doom-launch.csv --apply
    """
    from difflib import get_close_matches
    from ._text import read_windows_text_with_encoding as _read_windows_text_with_encoding
    from .rocketlauncher import (
        PCLAUNCHER_EXIT_METHODS,
        PCLAUNCHER_KEYS,
        _win_safe_stem,
        pclauncher_exit_method,
        pclauncher_key,
        read_pclauncher_section,
        set_pclauncher_keys,
    )

    if csv_file and (game or settings):
        raise click.UsageError("Use either --from-csv, or GAME with --set, not both.")
    if not csv_file and not (game and settings):
        raise click.UsageError("Give GAME and at least one --set KEY=VALUE, or --from-csv FILE.")

    problems: list[str] = []

    def _check_value(key: str, value: str, where: str) -> Optional[str]:
        if "\n" in value or "\r" in value:
            problems.append(f"{where}: an INI value can't hold a line break")
            return None
        if key == "ExitMethod":
            method = pclauncher_exit_method(value)
            if method is None:
                problems.append(f"{where}: ExitMethod {value!r} isn't one PCLauncher knows "
                                f"({', '.join(PCLAUNCHER_EXIT_METHODS)})")
            return method
        return value

    jobs: list[tuple[str, dict]] = []
    if csv_file:
        for line, name, cells in _read_pc_set_csv(Path(csv_file), problems):
            values = {}
            for key, value in cells.items():
                checked = _check_value(key, value, f"{Path(csv_file).name} line {line}")
                if checked is not None:
                    values[key] = checked
            jobs.append((name, values))
    else:
        lowered = {k.lower(): k for k in PCLAUNCHER_KEYS}
        values = {}
        for item in settings:
            if "=" not in item:
                problems.append(f"--set {item!r}: write it as KEY=VALUE (KEY= takes the key out)")
                continue
            name, value = item.split("=", 1)
            key = pclauncher_key(name)
            if key is None:
                near = get_close_matches(name.strip().lower(), list(lowered), n=1)
                hint = f" (did you mean {lowered[near[0]]}?)" if near else ""
                problems.append(f"--set {item!r}: {name.strip()!r} isn't a PCLauncher key{hint}")
                continue
            if key in values:
                problems.append(f"--set: {key} is given twice")
                continue
            value = value.strip()
            if not value:
                values[key] = None
                continue
            checked = _check_value(key, value, f"--set {key}")
            if checked is not None:
                values[key] = checked
        jobs.append((game, values))
    if problems:
        for problem in problems:
            err_console.print(f"[red]{escape(problem)}[/red]")
        sys.exit(1)

    config = _checked_cfg()
    if not config.rocketlauncher_dir:
        err_console.print("[red]rocketlauncher_dir not configured.[/red]")
        sys.exit(1)
    rl_base = Path(config.rocketlauncher_dir)
    stage = Path(output_dir) if output_dir else None
    module_dir = rl_base / "Modules" / "PCLauncher"

    try:
        db_names = list(load_database(system_name, config.databases_dir).games().keys())
    except Exception:  # noqa: BLE001
        db_names = []
    exact = set(db_names)
    by_lower: dict[str, str] = {}
    by_stem: dict[str, str] = {}
    for dbname in db_names:
        by_lower.setdefault(dbname.lower(), dbname)
        by_stem.setdefault(_win_safe_stem(dbname).lower(), dbname)

    def _staged(path: Path) -> Path:
        return stage / path.relative_to(rl_base) if stage else path

    def _exists(path: Path) -> bool:
        return path.exists() or (stage is not None and _staged(path).exists())

    files: dict[Path, dict] = {}

    def _load(path: Path) -> dict:
        if path not in files:
            source = _staged(path) if stage and _staged(path).exists() else path
            text, encoding = (_read_windows_text_with_encoding(source)
                              if source.exists() else ("", "utf-8"))
            files[path] = {"text": text, "original": text, "encoding": encoding}
        return files[path]

    _print_dry_run(apply_changes)
    console.print(Panel(f" pc-set: [cyan]{escape(system_name)}[/cyan] ", style="bold magenta"))
    changed = unchanged = 0
    skipped: list[str] = []
    for name, values in jobs:
        dbname = (name if name in exact else
                  by_lower.get(name.lower()) or by_stem.get(_win_safe_stem(name).lower()))
        section = dbname or name
        per_game = module_dir / system_name / f"{_win_safe_stem(section)}.ini"
        system_ini = module_dir / f"{system_name}.ini"
        ini = per_game if _exists(per_game) or not _exists(system_ini) else system_ini
        try:
            entry = _load(ini)
        except (OSError, UnicodeDecodeError) as exc:
            console.print(f"  [red]{escape(section)}: skipped, can't read {escape(str(ini))}: "
                          f"{escape(str(exc))}[/red]")
            skipped.append(name)
            continue
        if dbname is None and read_pclauncher_section(entry["text"], section) is None:
            console.print("  [red]" + escape(
                f"{name}: skipped, it isn't on the {system_name} wheel and no "
                f"PCLauncher INI has a [{name}] section") + "[/red]")
            skipped.append(name)
            continue
        values = dict(values)
        if values.get("Application") and "WorkingFolder" not in values:
            folder = _pc_program_folder(values["Application"])
            if folder:
                ordered: dict = {}
                for key, value in values.items():
                    ordered[key] = value
                    if key == "Application":
                        ordered["WorkingFolder"] = folder
                values = ordered
        new_text, changes = set_pclauncher_keys(entry["text"], section, values)
        try:
            new_text.encode(entry["encoding"], errors="surrogateescape")
        except UnicodeEncodeError:
            console.print(f"  [red]{escape(section)}: skipped, {escape(str(ini))} is "
                          f"{entry['encoding']} and can't hold these values[/red]")
            skipped.append(name)
            continue
        if not changes:
            unchanged += 1
            console.print(f"  [dim]{escape(section)}: already as asked[/dim]")
            continue
        entry["text"] = new_text
        changed += 1
        console.print(f"  [bold]{escape(section)}[/bold]  [dim]{escape(str(_staged(ini)))}[/dim]")
        for key, old, new in changes:
            before = "(not set)" if old is None else (old or "(empty)")
            after = "(taken out)" if new is None else (new or "(empty)")
            console.print(f"    {key}: [dim]{escape(before)}[/dim] → [green]{escape(after)}[/green]")
        for warning in _pc_set_warnings(read_pclauncher_section(new_text, section) or {}):
            console.print(f"    [yellow]![/yellow] {escape(warning)}")

    to_write = [(path, e) for path, e in files.items() if e["text"] != e["original"]]
    backed_up = 0
    if apply_changes:
        for path, e in to_write:
            dest = _staged(path)
            if stage is None and path.exists() and config.backup_before_modify:
                _generate_config_backup(path, config)
                backed_up += 1
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(dest, e["text"].encode(e["encoding"], errors="surrogateescape"))
    verb = ("would change" if not apply_changes else "staged" if stage else "changed")
    console.print(
        f"\n{changed} game(s) {verb} in {len(to_write)} INI file(s), "
        f"{unchanged} already as asked, {len(skipped)} skipped."
    )
    if apply_changes and backed_up:
        console.print(f"[dim]Backed up {backed_up} INI(s) first (backup_before_modify).[/dim]")
    if apply_changes and stage and to_write:
        console.print(f"[dim]The live INIs are unchanged; the new ones are under "
                      f"{escape(str(stage / 'Modules' / 'PCLauncher'))}.[/dim]")
    if skipped:
        sys.exit(1)


# ─── repath-system ────────────────────────────────────────────────────────────

@cli.command("repath-system")
@click.argument("system_name")
@click.option("--rom-path", "new_rom_path", required=True,
              help="New absolute path to the system's game folder "
                   "(e.g. J:\\\\Games\\\\Taito Type X).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write updated INIs (default: preview only).")
def repath_system(system_name, new_rom_path, apply_changes):
    """Re-prefix game paths in a PCLauncher system INI after moving games to a new drive.

    Updates the RocketLauncher files that name the system's game folder:

    \b
    1. Modules\\PCLauncher\\<System>.ini and Modules\\PCLauncher\\<System>\\*.ini:
       Application= and WorkingFolder= of every game whose path contains the
       system name as a folder.
    2. Settings\\<System>\\Emulators.ini: Rom_Path= gets the new folder.
       A Rom_Path of Modules\\PCLauncher\\<System> stays: it is where
       add-pc-system puts the wheel's INIs, not where the games are. With
       several ROM folders, only the one that moved changes.

    Each file is backed up before it changes. All other settings stay as they are.

    \b
    Use after you moved a system's game folder by hand. `migrate` moves folders
    itself, so it is not for files you already moved.

    \b
    Examples:
      spindoctor repath-system "Taito Type X" ^
          --rom-path "J:\\Games\\Taito Type X"
      spindoctor repath-system "Taito Type X" ^
          --rom-path "J:\\Games\\Taito Type X" --apply
    """
    from ._errors import humanize_oserror
    from .rocketlauncher import (
        _rl_ini_value,
        _update_rom_path_in_ini,
        names_pclauncher_folder,
        repath_pclauncher_system_ini,
        repath_rom_path,
    )

    config = _checked_cfg()

    rl_base = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    if not rl_base:
        console.print("[red]rocketlauncher_dir not configured.[/red]")
        raise SystemExit(1)
    try:
        new_rom_path = Config.clean_value("roms_dir", new_rom_path)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1)
    if not new_rom_path or not Path(new_rom_path).is_dir():
        console.print(f"[red]There is no folder {escape(new_rom_path)}.[/red] "
                      "Check the spelling, and that its drive is connected. Nothing was changed.")
        raise SystemExit(1)

    console.print(Panel(
        f" repath-system: [cyan]{escape(system_name)}[/cyan] ",
        style="bold magenta",
    ))

    if not apply_changes:
        console.print(
            "[yellow bold][DRY RUN][/yellow bold] No files will be written. "
            "Re-run with [cyan]--apply[/cyan] to commit.\n"
        )

    # Accumulate actionable items for the trailing summary.
    trailing: list[str] = []
    failed = False

    def cannot(ini: Path, exc: OSError) -> None:
        nonlocal failed
        failed = True
        console.print(f"  [red]Could not update {escape(str(ini))}: {escape(humanize_oserror(exc))}[/red]")

    # ── 1. PCLauncher INIs ───────────────────────────────────────────────────
    pclauncher = rl_base / "Modules" / "PCLauncher"
    system_ini = pclauncher / f"{system_name}.ini"
    game_inis = sorted((pclauncher / system_name).glob("*.ini"))
    console.print("[blue bold]PCLauncher INIs: Application and WorkingFolder[/blue bold]")
    skipped_games: list = []
    if not system_ini.exists() and not game_inis:
        console.print(f"  [yellow]Not found: {escape(str(system_ini))}[/yellow]")
    matched = False
    for ini in [system_ini] * system_ini.exists() + game_inis:
        try:
            # Dry-run first so we know what will change before touching the file.
            changes, skipped = repath_pclauncher_system_ini(ini, system_name, new_rom_path, apply=False)
            bak = None
            if apply_changes and changes:
                bak = _generate_config_backup(ini, config)
                repath_pclauncher_system_ini(ini, system_name, new_rom_path, apply=True)
        except OSError as exc:
            cannot(ini, exc)
            continue
        skipped_games += skipped
        matched = matched or bool(changes or skipped)
        if changes:
            console.print(f"  {escape(str(ini))}")
        for game, old_path, new_path in changes:
            verb, color = ("updated", "green") if apply_changes else ("would update", "yellow")
            gone = "" if os.path.exists(new_path.strip('"')) else " [yellow](not there)[/yellow]"
            console.print(f"  [{color}]{verb}[/{color}] {escape(f'[{game}]')}")
            console.print(f"    [dim]old:[/dim] {escape(old_path)}")
            console.print(f"    [dim]new:[/dim] {escape(new_path)}{gone}")
        if bak:
            console.print(f"  [dim]↳ Backed up to: {escape(str(bak))}[/dim]")
    if not matched and (system_ini.exists() or game_inis):
        console.print("  [dim]Nothing to change.[/dim]")
    if skipped_games:
        console.print(
            f"  [yellow]⚠ {len(skipped_games)} game(s) keep their path: see the summary below[/yellow]"
        )

    # ── 2. Emulators.ini(s) ──────────────────────────────────────────────────
    emu_inis = [
        (rl_base / "Settings" / system_name / "Emulators.ini", "ROMS"),   # folder layout
        (rl_base / "Settings" / f"{system_name}.ini", "Settings"),        # flat layout
    ]
    console.print("\n[blue bold]Emulators.ini — Rom_Path[/blue bold]")
    found_any_emu = False
    for emu_ini, section in emu_inis:
        if not emu_ini.exists():
            continue
        found_any_emu = True
        current = _rl_ini_value(emu_ini, section, "Rom_Path")
        rom_path = repath_rom_path(current, system_name, new_rom_path, rl_base) if current else new_rom_path
        if rom_path is None:
            console.print(f"  [yellow]kept Rom_Path={escape(current)} in {escape(str(emu_ini))}[/yellow]")
            trailing.append(
                f"  [yellow]⚠ Could not update Rom_Path in {escape(str(emu_ini))}[/yellow]\n"
                "    Reason: it holds several ROM folders, and it isn't clear which one moved.\n"
                "    Fix: change that folder in RocketLauncherUI."
            )
        elif current and rom_path == current:
            why = ("its games are found through their PCLauncher INIs"
                   if "|" not in current and names_pclauncher_folder(current, system_name) else "already there")
            console.print(f"  [dim]kept Rom_Path={escape(current)} in {emu_ini}: {why}[/dim]")
        elif apply_changes:
            baks: "list[Path]" = []
            try:
                changed = _update_rom_path_in_ini(
                    emu_ini, rom_path, backup=lambda ini: baks.append(_generate_config_backup(ini, config)))
            except OSError as exc:
                cannot(emu_ini, exc)
                continue
            verb_str = "updated" if changed else "no Rom_Path= found in"
            color = "green" if changed else "dim"
            console.print(f"  [{color}]{verb_str}[/{color}] {emu_ini}")
            for bak in baks:
                console.print(f"  [dim]↳ Backed up to: {bak}[/dim]")
        else:
            console.print(
                f"  [yellow]would update[/yellow] "
                f"Rom_Path= → [green]{escape(rom_path)}[/green] in {emu_ini}"
            )
    if not found_any_emu:
        console.print(
            f"  [dim]No Emulators.ini found for '{system_name}' — skipping.[/dim]"
        )

    if not apply_changes:
        console.print(
            "\n[yellow bold][DRY RUN][/yellow bold] "
            "Re-run with [cyan]--apply[/cyan] to write changes."
        )

    # ── Trailing actionable summary ───────────────────────────────────────────
    for game, path in skipped_games:
        trailing.append(
            f"  [yellow]⚠ Could not repath {escape(f'[{game}]')}[/yellow]\n"
            f"    Application= [dim]{escape(path)}[/dim]\n"
            f"    Reason: no folder in it is named [cyan]{escape(repr(system_name))}[/cyan], or the game isn't in the new folder.\n"
            f"    Fix: update this entry manually or run\n"
            f"      [cyan]spindoctor pc-fix-exe \"{escape(system_name)}\" \"{escape(game)}\" --exe \"<correct path>\" --apply[/cyan]"
        )
    if trailing:
        console.print(
            "\n[bold yellow]─── Actionable items ───────────────────────────────[/bold yellow]"
        )
        for msg in trailing:
            console.print(msg)
    if failed:
        raise SystemExit(1)


# ─── organize ─────────────────────────────────────────────────────────────────

@cli.command("organize")
@click.argument("system_name")
@click.option("--no-sort", is_flag=True,
              help="Skip generating per-axis sort databases (genre/year/...).")
@click.option("--axes", default=",".join(("genre", "manufacturer", "year", "letter")),
              help="Comma-separated sort axes to generate. Default: all four.")
@click.option("--overwrite-sort", is_flag=True,
              help="Replace existing sort-database files (default: skip them).")
@click.option("--restructure", is_flag=True,
              help="Plan ROM folder restructuring for systems that need it "
                   "(PS3, multi-disc PS2/Saturn/Dreamcast). Dry-run by default.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the sort wheels and, with --restructure, move the files. "
                   "Default: dry-run preview.")
@click.option("--undo", is_flag=True,
              help="Reverse the latest restructure manifest for this system. "
                   "Leaves the sort wheels alone.")
def organize(system_name, no_sort, axes, overwrite_sort, restructure,
             apply_changes, undo):
    """Populate sort wheels and (optionally) restructure ROMs into folders.

    \b
    What this does:
      • Sort wheels — writes per-axis sub-databases under
        Databases/<SYSTEM>/{Genre,Manufacturer,Year,Letter}/<bucket>.xml
        so HyperSpin can render "Sort by genre / year / letter / manufacturer".
        Touches only XML; never moves ROM files.
      • --restructure (opt-in) — for systems that need per-game folders
        (PS3, multi-disc PS2/Saturn/Dreamcast) plans the moves and writes a
        manifest you can undo.
    Both only show what they would do unless --apply is set.

    \b
    Examples:
      spindoctor organize "Sony Playstation"
      spindoctor organize "Sony Playstation" --apply
      spindoctor organize "Sony Playstation 3" --restructure
      spindoctor organize "Sony Playstation 3" --restructure --apply
      spindoctor organize "Sony Playstation 3" --undo
    """
    from .database import write_sort_databases
    from .organize import (
        apply_restructure, find_latest_manifest, plan_restructure, undo_restructure,
    )

    config = _checked_cfg()

    console.print(Panel(f" organize: {system_name} ", style="bold blue"))

    # 1. Undo restructure ──────────────────────────────────────────────────────
    if undo:
        console.print("[blue bold]Undo restructure[/blue bold]")
        manifest = find_latest_manifest(system_name, Path(config.roms_dir))
        if not manifest:
            console.print(f"  [yellow]No restructure manifest found for {system_name}.[/yellow]")
            return
        console.print(f"  Reverting from {manifest.name}")
        summary = undo_restructure(manifest)
        console.print(
            f"  [green]+[/green] reverted {summary['moves_reverted']} moves, "
            f"removed {summary['creates_removed']} generated file(s)"
        )
        for err in summary["errors"]:
            console.print(f"  [red]✗[/red] {err}")
        if summary["errors"]:
            sys.exit(1)
        return

    # 2. Sort databases ────────────────────────────────────────────────────────
    if not no_sort:
        console.print("[blue bold]Sort databases[/blue bold]")
        db = load_database(system_name, config.databases_dir)
        games = list(db.games().values())
        if not games:
            console.print(f"  [yellow]No games in database for {system_name}.[/yellow]")
        else:
            axis_list = tuple(a.strip().lower() for a in axes.split(",") if a.strip())
            written = write_sort_databases(
                system_name, games, config.databases_dir,
                axes=axis_list, overwrite=overwrite_sort,
                tmp_dir=config.effective_atomic_tmp_dir,
                dry_run=not apply_changes,
            )
            for axis, paths in written.items():
                if paths:
                    replaces = 0 if apply_changes else sum(p.exists() for p in paths)
                    console.print(
                        f"  [green]+[/green] {axis}: "
                        f"{'' if apply_changes else 'would write '}{len(paths)} file(s) "
                        f"under {config.databases_dir / system_name / axis.capitalize()}"
                        + (f" ([yellow]replacing {replaces}[/yellow])" if replaces else "")
                    )
                else:
                    console.print(f"  [dim]·[/dim] {axis}: no buckets / nothing to write")
            if not apply_changes and any(written.values()):
                console.print(
                    "[yellow]Dry-run.[/yellow] No sort wheels written. "
                    "Re-run with [cyan]--apply[/cyan] to write them."
                )
    else:
        console.print("[dim]Sort databases — skipped.[/dim]")

    # 3. Restructure ROM layout ────────────────────────────────────────────────
    if not restructure:
        return

    console.print("\n[blue bold]ROM restructure[/blue bold]")
    plan = plan_restructure(system_name, Path(config.roms_dir))

    for note in plan.notes:
        console.print(f"  [dim]{note}[/dim]")

    if plan.empty:
        console.print(f"  [green]No restructuring needed for {system_name}.[/green]")
        return

    tbl = Table(title=f"Plan ({plan.layout})", box=box.SIMPLE)
    tbl.add_column("From", style="yellow")
    tbl.add_column("→")
    tbl.add_column("To", style="green")
    for m in plan.moves:
        tbl.add_row(Path(m.src).name, "→", str(Path(m.dest).relative_to(Path(plan.roms_dir))))
    console.print(tbl)

    if plan.creates:
        console.print(f"  Will write {len(plan.creates)} playlist(s):")
        for c in plan.creates:
            console.print(f"    [dim]+[/dim] {Path(c.path).relative_to(Path(plan.roms_dir))}")
    if plan.skipped:
        console.print(
            f"  [dim]Skipping {len(plan.skipped)} item(s) "
            f"already organized.[/dim]"
        )

    if not apply_changes:
        console.print(
            "\n[yellow]Dry-run.[/yellow] Re-run with [cyan]--apply[/cyan] to execute."
        )
        return

    try:
        manifest = apply_restructure(plan)
    except FileExistsError as e:
        err_console.print(f"[red]Aborted:[/red] {e}")
        sys.exit(1)
    console.print(
        f"  [green]✓[/green] Applied. Manifest: {manifest.name}\n"
        f"  Run [cyan]spindoctor organize {system_name} --undo[/cyan] to revert."
    )


# ─── backup / restore ─────────────────────────────────────────────────────────

@cli.group("backup")
def backup_group():
    """Back up or restore the SpinDoctor library.

    Copy any combination of components (games, media, databases, emulators,
    rocketlauncher, ledblinky, settings) into a dated backup folder under a
    target directory. Each backup is self-describing and can be restored in
    full or in part later.

    \b
    Subcommands:
      create    Create a new backup
      list      List backups under a target directory
      info      Show what's inside a backup
      restore   Restore a backup back to the original (or current) paths
    """


def _print_old_paths(rl_dir, moved, which) -> None:
    """Name RocketLauncher's settings files with the path a *moved* folder no longer has."""
    from .migrate import find_old_paths

    groups = find_old_paths(rl_dir, moved)
    if not groups:
        return
    console.print(f"\n[yellow]These RocketLauncher settings still name the {which} folder, "
                  "so their games may not start:[/yellow]")
    for fix, files in groups.items():
        console.print(f"  [cyan]{escape(fix)}[/cyan]")
        for line in files[:10]:
            console.print(f"    {escape(line)}")
        if len(files) > 10:
            console.print(f"    and {len(files) - 10} more")


def _print_hyperspin_old_paths(hyperspin_dir, moved, which) -> None:
    """Name HyperSpin's settings files with the path a *moved* folder no longer has."""
    from .migrate import hyperspin_old_paths

    _print_some(f"These HyperSpin settings still name {which} folder. Change it in HyperHQ, or with "
                "spindoctor fix-paths (in the GUI: Migration, \"Fix paths\"):",
                hyperspin_old_paths(hyperspin_dir, moved))


def _print_path_changes(plan, *, every_line: bool) -> None:
    """The settings files a fix-paths *plan* changes, with each value or with the first one of every file."""
    by_file: dict = {}
    for change in plan.changes:
        by_file.setdefault(change.file, []).append(change)
    for number, (file, changes) in enumerate(by_file.items()):
        if every_line:
            _print_as_is(file, style="cyan")
            for c in changes:
                _print_as_is(f"  line {c.line}, {c.key}: {c.old} → {c.new}")
        elif number == 20:
            console.print(f"  · and {len(by_file) - number} more file(s); add --verbose to list every line")
            break
        else:
            first = changes[0]
            more = f", and {len(changes) - 1} more" if len(changes) > 1 else ""
            _print_as_is(f"  · {file}: {first.old} → {first.new}{more}")


def _print_as_is(text: str, style: str = "") -> None:
    """*text* on one line. ``escape`` would double the backslash at the end of ``E:\\``."""
    console.print(text, style=style or None, markup=False, highlight=False, soft_wrap=True)


def _print_some(title: str, lines: list, *, style: str = "yellow", most: int = 10, where: str = "") -> None:
    """A heading and the first few of *lines*, which can be thousands."""
    if not lines:
        return
    console.print(f"\n[{style}]{title}[/{style}]")
    for line in lines[:most]:
        console.print(f"  · {escape(line)}")
    if len(lines) > most:
        console.print(f"  · and {len(lines) - most} more{where}")


@backup_group.command("create")
@click.option("--target", type=click.Path(file_okay=False), default=None,
              help="Destination folder for the backup. A new dated subfolder "
                   "named 'spindoctor-backup-YYYYMMDD_HHMMSS[-LABEL]/' is "
                   "created under it. Defaults to backup_dir from config.")
@click.option("--include", default="all",
              help="Comma-separated components to back up. Choices: roms, "
                   "databases, media, hyperspin-app (HyperSpin.exe, Settings, and "
                   "the rest of the HyperSpin folder), emulators, rocketlauncher, "
                   "ledblinky, settings, all. Aliases: games→roms, "
                   "hyperspin→databases+media, config→settings. Default: all.")
@click.option("--label", default=None,
              help="Optional suffix appended to the backup folder name (e.g. "
                   "'pre-migration', 'weekly'). Characters a folder name can't "
                   "have become '_'.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the backup. Without this flag, prints a dry-run plan.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit the plan as JSON and change nothing: the size of each component, and the "
                   "free space at the target.")
@click.option("--verbose", is_flag=True,
              help="Print each file/folder being copied.")
def backup_create(target, include, label, apply_changes, as_json, verbose):
    """Create a new backup of selected library components.

    A file that can't be read doesn't stop the rest: the backup is marked
    incomplete, with the reasons, and the command exits with code 1. The same
    goes for a component whose folder isn't there, such as an unplugged drive.

    \b
    Examples:
      # Dry-run — see what would be backed up (uses backup_dir from config)
      spindoctor backup create

      # Dry-run with explicit target
      spindoctor backup create --target E:\\Backups

      # Full backup of everything
      spindoctor backup create --target E:\\Backups --apply

      # Just settings + databases
      spindoctor backup create --target E:\\Backups --include settings,databases --apply

      # Just the games (ROM files)
      spindoctor backup create --target E:\\Backups --include games --apply

      # Tagged backup — folder is suffixed with -pre-migration
      spindoctor backup create --target E:\\Backups --label pre-migration --apply
    """
    from .backup import (
        apply_backup, format_bytes, free_bytes, normalize_components,
        plan_backup,
    )

    config = _cfg()
    resolved_target = target or getattr(config, "backup_dir", "") or ""
    if not resolved_target:
        err_console.print(
            "[red]No backup target: pass --target or set backup_dir in config "
            "(spindoctor config set backup_dir <path>).[/red]"
        )
        sys.exit(1)
    target_root = Path(resolved_target).expanduser()

    try:
        components = normalize_components(include.split(","))
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    if not components:
        err_console.print("[red]--include resolved to no components.[/red]")
        sys.exit(1)

    if as_json:
        plan = plan_backup(config, target_root, components, label=label)
        click.echo(json.dumps({
            "target": str(target_root), "free_bytes": free_bytes(target_root), "total_bytes": plan.total_bytes,
            "parts": [{"component": i.component, "from": i.src, "size_bytes": i.size_bytes} for i in plan.items],
            "skipped": plan.skipped, "problems": plan.problems, "left_out": plan.left_out,
        }, indent=2))
        return

    console.print(Panel(f" backup create → {target_root} ", style="bold blue"))
    console.print(f"Components: [cyan]{', '.join(components)}[/cyan]")

    plan = plan_backup(config, target_root, components, label=label)

    if plan.skipped:
        console.print("\n[yellow]Skipped:[/yellow]")
        for s in plan.skipped:
            console.print(f"  [dim]· {escape(s)}[/dim]")

    if plan.empty:
        if plan.problems:
            err_console.print("\n[red]Nothing could be backed up.[/red]")
            sys.exit(1 if apply_changes else 0)
        console.print("\n[green]Nothing to back up.[/green]")
        return

    left_out_of = "Not in this backup:"
    if not apply_changes:
        _print_some(left_out_of, plan.left_out, most=len(plan.left_out) if verbose else 10)
    console.print(_transfer_plan_table(plan.items, "Backup plan"))
    console.print(f"Backup root: [bold]{plan.backup_root}[/bold]")
    total = plan.total_bytes
    console.print(f"Total to copy: [bold]{format_bytes(total)}[/bold]")
    free = free_bytes(target_root)
    if free:
        marker = "[green]✓[/green]" if free > total else "[red]✗[/red]"
        console.print(f"Free at target: {format_bytes(free)} {marker}")
        if free <= total and apply_changes:
            err_console.print(
                "[red]Aborted:[/red] target drive does not have enough free space."
            )
            sys.exit(1)

    if not apply_changes:
        if plan.problems:
            console.print("\n[red]This backup would be incomplete:[/red] see Skipped above.")
        console.print(
            "\n[yellow]Dry-run.[/yellow] Re-run with [cyan]--apply[/cyan] to execute."
        )
        return

    with _make_progress(bold=True, count=True, elapsed=True) as progress:
        task = progress.add_task("Backing up", total=len(plan.items))

        def _cb(item, status):
            if status == "start":
                progress.update(
                    task,
                    description=f"Backing up {item.component}: {Path(item.src).name}",
                )
                if verbose:
                    progress.console.print(
                        f"[dim]\\[verbose] copying {escape(f'{item.src} → {item.dest}')}[/dim]"
                    )
            elif status == "done":
                progress.update(task, advance=1)

        try:
            backup_root = apply_backup(plan, config, progress_cb=_cb)
        except (FileExistsError, OSError) as e:
            from ._errors import humanize_oserror
            err_console.print(
                f"[red]Aborted:[/red] {humanize_oserror(e, action='write the backup')}"
            )
            sys.exit(1)

    _print_some(left_out_of, plan.left_out, where=". All are in the backup's manifest.json.")
    if plan.problems:
        _print_some("These are missing from it:", plan.problems, style="red",
                    where=". All are in the backup's manifest.json.")
        err_console.print(f"\n[red]Backup incomplete:[/red] {escape(str(backup_root))}")
        console.print("  Everything else was copied. Fix the above, and back up again.")
        sys.exit(1)
    console.print(f"\n[green]✓[/green] Backup complete: {escape(str(backup_root))}")
    console.print(
        f"  Run [cyan]spindoctor backup restore --backup \"{escape(str(backup_root))}\"[/cyan] "
        f"to restore."
    )


@backup_group.command("list")
@click.option("--target", type=click.Path(file_okay=False), default=None,
              help="Folder where backups live (the same path passed to "
                   "`backup create --target`), or one backup. Defaults to backup_dir from config.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit JSON instead of a human-readable table — used by "
                   "the GUI's Backup & Restore tab.")
def backup_list(target, as_json):
    """List backups under a target folder.

    \b
    The status says whether a backup can be trusted:
      complete    everything it should have was copied
      incomplete  some files or folders couldn't be copied (see `backup info`)
      unfinished  it was cut off, or is still being made
      unchecked   an older version of SpinDoctor made it, and didn't note
                  whether everything was copied
      damaged     its manifest.json can't be read
    """
    from .backup import (
        MANIFEST_FILENAME, configured_folders, cut_off_restores, describe_backup, format_bytes, list_backups,
    )

    config = _cfg()
    resolved_target = target or getattr(config, "backup_dir", "") or ""
    if not resolved_target:
        err_console.print(
            "[red]No target: pass --target or set backup_dir in config "
            "(spindoctor config set backup_dir <path>).[/red]"
        )
        sys.exit(1)
    target_root = Path(resolved_target).expanduser()
    itself = (target_root / MANIFEST_FILENAME).is_file()
    backups = [describe_backup(b, config) for b in ([target_root] if itself else list_backups(target_root))]
    if as_json:
        # The GUI's "Your backups" table shows these entries as they are.
        for entry in backups:
            if entry["status"] == "damaged":
                entry["malformed"] = True
        click.echo(json.dumps(backups, indent=2))
        return
    if not backups:
        console.print(f"[yellow]No backups found under {escape(str(target_root))}.[/yellow]")
    else:
        tbl = Table(title=f"Backups under {target_root}", box=box.SIMPLE)
        tbl.add_column("Backup", style="cyan")
        tbl.add_column("Status")
        tbl.add_column("Timestamp")
        tbl.add_column("Components")
        tbl.add_column("Size", justify="right")
        for b in backups:
            color = {"complete": "default", "unchecked": "yellow"}.get(b["status"], "red")
            tbl.add_row(escape(b["name"]), f"[{color}]{b['status']}[/{color}]",
                        escape(b["timestamp"]), escape(", ".join(b["components"])) or "[dim]none[/dim]",
                        format_bytes(b["size_bytes"]))
        console.print(tbl)
    _print_some("Restores that were cut off:", cut_off_restores(configured_folders(config)), style="red")


@backup_group.command("info")
@click.option("--backup", "backup_path", type=click.Path(file_okay=False),
              required=True,
              help="Path to a backup folder (created by `backup create`).")
def backup_info(backup_path):
    """Show what's inside a backup."""
    from .backup import STATUS_NOTES, format_bytes, read_manifest

    backup_root = Path(backup_path).expanduser()
    try:
        data = read_manifest(backup_root)
    except (OSError, ValueError) as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)

    console.print(Panel(f" {backup_root.name} ", style="bold blue"))
    console.print(f"Created: [cyan]{data.get('timestamp', '?')}[/cyan]")
    console.print(f"Path:    [dim]{backup_root}[/dim]")
    status = data["status"]
    color = {"complete": "default", "unchecked": "yellow"}.get(status, "red")
    console.print(f"Status:  [{color}]{status}[/{color}]")
    if STATUS_NOTES[status]:
        console.print(f"  {STATUS_NOTES[status]}")

    items = data["items"]
    if not items:
        console.print("\n[yellow]Backup contains no components.[/yellow]")
    else:
        tbl = Table(title="Components", box=box.SIMPLE)
        tbl.add_column("Component", style="cyan")
        tbl.add_column("Original source", style="yellow")
        tbl.add_column("Size", justify="right")
        for i in items:
            tbl.add_row(i["component"], str(i.get("src", "?")), format_bytes(i["size_bytes"]))
        console.print(tbl)
        total = sum(i["size_bytes"] for i in items)
        console.print(f"Total: [bold]{format_bytes(total)}[/bold]")
    _print_some("Missing from it:", data["problems"], style="red",
                where=". All are in the backup's manifest.json.")
    _print_some("Never in it:", data["left_out"], where=". All are in the backup's manifest.json.")


@backup_group.command("restore")
@click.option("--backup", "backup_path", type=click.Path(file_okay=False),
              required=True,
              help="Path to the backup folder to restore.")
@click.option("--include", default=None,
              help="Comma-separated components to restore (default: every "
                   "component recorded in the backup). Same vocabulary as "
                   "`backup create --include`.")
@click.option("--use-current-paths", is_flag=True,
              help="Restore each component to the path currently set in "
                   "~/.spindoctor/config.json instead of the path recorded "
                   "in the backup manifest. Useful when drive letters changed.")
@click.option("--overwrite", is_flag=True,
              help="Replace the files in existing destination folders. Files that "
                   "aren't in the backup stay. Without this flag, restore aborts if "
                   "any destination is non-empty, except SpinDoctor's own settings.")
@click.option("--keep-newer", is_flag=True,
              help="With --overwrite: SpinDoctor's own files that are newer than the "
                   "backup's stay, as they do without it.")
@click.option("--json", "as_json", is_flag=True,
              help="Emit the plan as JSON and change nothing — used by the GUI's "
                   "restore window.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the restore. Without this flag, prints a dry-run plan.")
@click.option("--verbose", is_flag=True,
              help="Print each file/folder being restored.")
def backup_restore(backup_path, include, use_current_paths, overwrite, keep_newer, as_json, apply_changes,
                   verbose):
    """Restore from a backup back to the library paths.

    Files that aren't in the backup stay where they are. SpinDoctor's own
    settings are merged into the current ones: without --overwrite, or with
    --keep-newer, files newer than the backup's stay. Folder settings that differ
    from the backup's are kept with --use-current-paths, and wherever the
    backup's folder doesn't exist.

    A component that can't be restored doesn't stop the others; the command
    then exits with code 1.

    \b
    Examples:
      # Dry-run — see what would be restored
      spindoctor backup restore --backup E:\\Backups\\spindoctor-backup-20260428_120000

      # Full restore
      spindoctor backup restore --backup E:\\... --apply

      # Just restore settings (config + favorites)
      spindoctor backup restore --backup E:\\... --include settings --apply

      # Drive letters changed since the backup — route everything to the
      # paths now in config.json
      spindoctor backup restore --backup E:\\... --use-current-paths --apply

      # Replace existing folders on disk (LEDBlinky's current files are saved
      # first, as a new backup next to this one)
      spindoctor backup restore --backup E:\\... --overwrite --apply
    """
    from .backup import (
        STATUS_NOTES, MoveByHand, PartlyRestored, apply_restore, cut_off_restores, folders_since_backup,
        format_bytes, is_in_the_way, moved_folders, overlap, plan_restore, restore_effect, restore_shortage,
        saved_before_restore, settings_kept,
    )

    backup_root = Path(backup_path).expanduser()
    components = None
    if include:
        components = [c.strip() for c in include.split(",") if c.strip()]

    config = _cfg()

    try:
        plan = plan_restore(
            backup_root,
            components=components,
            use_current_config=config if use_current_paths else None,
        )
    except (OSError, ValueError) as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)

    effects = {i.component: restore_effect(i, overwrite=overwrite and not keep_newer) for i in plan.items}
    in_the_way = [i.dest for i in plan.items if is_in_the_way(i)]
    overlaps = [overlap(i) for i in plan.items if overlap(i)]
    notes = [f"SpinDoctor's settings: {line}." for line in settings_kept(plan, overwrite=overwrite and not keep_newer)]
    notes += cut_off_restores(i.dest for i in plan.items)
    if not use_current_paths:
        moved = moved_folders(plan, config)
        if moved:
            notes.append("The backup's folders aren't the ones SpinDoctor uses now. Without "
                         "--use-current-paths, files go to: " + "; ".join(moved) + ".")
    saved_first = overwrite and bool(saved_before_restore(plan))
    if as_json:
        mine = next((i for i in plan.items if i.component == "settings"), None)
        click.echo(json.dumps({
            "backup": str(backup_root),
            "status": plan.status,
            "status_note": STATUS_NOTES[plan.status],
            "parts": [{"component": i.component, "from": i.original, "to": i.dest, "size_bytes": i.size_bytes,
                       "replaced": effects[i.component].replaced,
                       "changed": len(effects[i.component].changed),
                       "kept": effects[i.component].kept,
                       "newer": len(effects[i.component].newer)} for i in plan.items],
            "not_chosen": plan.not_chosen,
            "skipped": plan.skipped,
            "in_the_way": [] if overwrite else in_the_way,
            "overlaps": overlaps,
            "notes": notes,
            "shortage": restore_shortage(plan),
            "newer_settings": restore_effect(mine, overwrite=False).newer if mine else [],
            "saved_first": ["ledblinky"] if saved_first else [],
        }, indent=2))
        return

    console.print(Panel(f" backup restore ← {backup_root.name} ", style="bold blue"))
    if plan.status != "complete":
        color = "yellow" if plan.status == "unchecked" else "red"
        console.print(f"[{color}]This backup is {plan.status}.[/{color}] {STATUS_NOTES[plan.status]}"
                      + (" See [cyan]backup info[/cyan] for which." if plan.problems else ""))

    if plan.skipped:
        console.print("[yellow]Skipped:[/yellow]")
        for s in plan.skipped:
            console.print(f"  [dim]· {escape(s)}[/dim]")
    if plan.not_chosen:
        console.print("[yellow]In the backup, but not chosen:[/yellow] " + ", ".join(plan.not_chosen))

    if plan.empty:
        console.print("\n[green]Nothing to restore.[/green]")
        return

    console.print(_transfer_plan_table(plan.items, "Restore plan", "From backup", "Restored to"))
    console.print(f"Total to restore: [bold]{format_bytes(plan.total_bytes)}[/bold]")
    for item in plan.items:
        effect = effects[item.component]
        rest = ("the rest of that folder" if item.component == "hyperspin-app" else
                f"{effect.kept} file(s) the backup doesn't have")
        newer = f"{len(effect.newer)} newer than the backup's, and " if effect.newer else ""
        console.print(f"  · {item.component}: replaces {effect.replaced} file(s), keeps {newer}{rest}")
        if effect.changed:
            some = ", ".join(effect.changed[:5])
            more = f", and {len(effect.changed) - 5} more" if len(effect.changed) > 5 else ""
            console.print(f"    [yellow]Not the same as the backup's: {len(effect.changed)}:[/yellow] "
                          f"{escape(some)}{more}")
    for note in notes:
        console.print(f"[yellow]{escape(note)}[/yellow]")

    # Warn about clobbering
    if in_the_way and not overwrite:
        console.print(
            "\n[red]The following destinations already exist[/red] "
            "(pass [cyan]--overwrite[/cyan] to replace the files in them):"
        )
        for dest in in_the_way:
            console.print(f"  · {escape(dest)}")
        if apply_changes:
            err_console.print(
                "[red]Aborted:[/red] nothing was changed. Re-run with --overwrite."
            )
            sys.exit(1)

    if saved_first:
        console.print("\nThe current LEDBlinky files are saved first, as a new backup in "
                      f"[cyan]{escape(str(backup_root.parent))}[/cyan], or in your backup folder or beside "
                      "LEDBlinky when that isn't possible.")

    if not apply_changes:
        shortage = restore_shortage(plan)
        for problem in filter(None, [*overlaps, shortage]):
            console.print(f"\n[red]{escape(problem)}[/red]")
        console.print(
            "\n[yellow]Dry-run.[/yellow] Re-run with [cyan]--apply[/cyan] to execute."
        )
        return

    from ._errors import humanize_oserror

    def _why(exc) -> str:
        return humanize_oserror(exc) if isinstance(exc, OSError) else str(exc)

    with _make_progress(bold=True, count=True, elapsed=True) as progress:
        task = progress.add_task("Restoring", total=len(plan.items))

        def _cb(item, status):
            if status == "start":
                progress.update(
                    task,
                    description=f"Restoring {item.component} → {Path(item.dest).name}",
                )
                if verbose:
                    progress.console.print(
                        f"[dim]\\[verbose] restoring {escape(f'{item.src} → {item.dest}')}[/dim]"
                    )
            elif status == "done":
                progress.update(task, advance=1)

        try:
            apply_restore(plan, overwrite=overwrite, keep_newer=keep_newer, progress_cb=_cb)
        except (OSError, ValueError) as e:
            if not plan.failed:
                err_console.print(f"[red]Aborted:[/red] {escape(_why(e))}")
                sys.exit(1)

    if plan.restored:
        console.print(f"\n[green]✓[/green] Restored {len(plan.restored)} component(s): "
                      f"{', '.join(plan.restored)}.")
    for note in plan.notes:
        console.print(f"[yellow]{escape(note)}[/yellow]")
    for component, exc in plan.failed:
        rest = ("" if isinstance(exc, MoveByHand) else
                "The rest of it is restored." if isinstance(exc, PartlyRestored)
                else "Nothing of it was replaced.")
        err_console.print(f"[red]✗ {component}:[/red] {escape(_why(exc))} {rest}")
    by_hand = {component for component, exc in plan.failed if isinstance(exc, MoveByHand)}
    for note in cut_off_restores(i.dest for i in plan.items if i.component not in by_hand):
        err_console.print(f"[red]{escape(note)}[/red]")
    places = folders_since_backup(plan, _cfg()) if use_current_paths else []
    if places and "rocketlauncher" in plan.restored:
        now = next(i.dest for i in plan.items if i.component == "rocketlauncher")
        _print_old_paths(next((old for old, new in places if new == now), now), places, "old")
    if places and "hyperspin-app" in plan.restored:
        _print_hyperspin_old_paths(next(i.dest for i in plan.items if i.component == "hyperspin-app"), places, "an old")
    if plan.failed:
        sys.exit(1)


# ─── per-modify sidecar backups (.YYYYMMDD_HHMMSS.bak files) ─────────────────


@backup_group.group("sidecar")
def backup_sidecar_group():
    """List and restore the per-modify ``.YYYYMMDD_HHMMSS.bak`` sidecars
    SpinDoctor's apply commands write next to each mutated file.

    These are distinct from ``backup create / restore`` — those operate
    on full library backup folders, while sidecars are tiny per-file
    snapshots written automatically when ``backup_before_modify`` is on
    (the default). Use these subcommands to inspect or roll back a
    single bad edit (e.g. a Main Menu.xml that left HyperSpin throwing
    "Error creating main menu").
    """


@backup_sidecar_group.command("list")
@click.argument("file", required=False, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--json", "as_json", is_flag=True,
              help="Emit JSON instead of a human-readable table — used by the GUI.")
def backup_sidecar_list(file, as_json):
    """List ``.YYYYMMDD_HHMMSS.bak`` siblings of FILE, newest first.

    Without FILE, list every copy that can undo one change, newest first: those
    of single files, what a reset of the favorites or play statistics deleted
    (put back with `scrub-restore`), and backups of LEDBlinky alone (put back
    with `backup restore --include ledblinky`).

    \b
    Examples:
      # See every change that can be undone
      spindoctor backup sidecar list

      # See every Main Menu.xml backup currently on disk
      spindoctor backup sidecar list "D:/HyperSpin/Databases/Main Menu/Main Menu.xml"
    """
    if file is None:
        _list_saved_copies(as_json)
        return
    file = file.expanduser()
    matches = _find_sidecars(file, _cfg())
    if as_json:
        click.echo(json.dumps([
            {
                "path": str(p),
                "name": p.name,
                "size": p.stat().st_size,
                "mtime": p.stat().st_mtime,
            } for p in matches
        ], indent=2))
        return
    if not matches:
        console.print(
            f"[yellow]No .bak sidecars found for {file}.[/yellow]"
        )
        return
    tbl = Table(title=f"Sidecar backups of {file.name}", box=box.SIMPLE)
    tbl.add_column("Name", style="cyan")
    tbl.add_column("Size", justify="right")
    tbl.add_column("Modified", style="dim")
    for p in matches:
        st = p.stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        tbl.add_row(p.name, f"{st.st_size:,} B", mtime)
    console.print(tbl)


def _list_saved_copies(as_json: bool) -> None:
    from .backup import format_bytes
    from .saved_copies import saved_copies

    config = _cfg()
    if config.load_error:
        _check_config(config)
    copies = saved_copies(config)
    if as_json:
        click.echo(json.dumps([
            {"kind": c.kind, "path": str(c.path), "file": str(c.file) if c.file else "", "what": c.what,
             "when": c.when.isoformat() if c.when else "", "size": c.size_bytes} for c in copies
        ], indent=2))
        return
    if not copies:
        console.print("[yellow]No copies found. SpinDoctor makes one before it changes a file, while "
                      "backup_before_modify is on.[/yellow]")
        return
    tbl = Table(title="Changes that can be undone", box=box.SIMPLE)
    for name in ("When", "What", "Copy"):
        tbl.add_column(name, style="cyan" if name == "What" else None)
    tbl.add_column("Size", justify="right")
    for c in copies:
        tbl.add_row(f"{c.when:%Y-%m-%d %H:%M:%S}" if c.when else "?", escape(c.what), escape(str(c.path)),
                    format_bytes(c.size_bytes))
    console.print(tbl)


@backup_sidecar_group.command("restore")
@click.argument("file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--from", "source",
              type=click.Path(exists=True, dir_okay=False, path_type=Path),
              required=True,
              help="The .YYYYMMDD_HHMMSS.bak sidecar to restore (use "
                   "``backup sidecar list`` to see options).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the restore. Without this flag, prints the "
                   "intended copy as a dry-run.")
def backup_sidecar_restore(file, source, apply_changes):
    """Restore FILE from a ``.YYYYMMDD_HHMMSS.bak`` sidecar.

    Backs up the current FILE first (when it exists) so the restore
    itself can be rolled back via another ``backup sidecar restore``
    call — undo is one of the things the per-modify sidecars exist for
    and ``--apply`` shouldn't be a one-way door.

    \b
    Examples:
      # Dry-run (default) — see what would happen
      spindoctor backup sidecar restore "D:/.../Main Menu.xml" \\
          --from "D:/.../Main Menu.20260519_153045.bak"

      # Commit the restore
      spindoctor backup sidecar restore "D:/.../Main Menu.xml" \\
          --from "D:/.../Main Menu.20260519_153045.bak" --apply
    """
    file = file.expanduser()
    source = source.expanduser()
    if not source.name.lower().endswith(".bak"):
        err_console.print(
            f"[red]Refusing:[/red] --from must point to a .bak file, "
            f"got {source.name}."
        )
        sys.exit(1)
    if not _is_sidecar_of(file, source):
        err_console.print(
            f"[red]Refusing:[/red] {source.name} doesn't look like a "
            f"sidecar of {file.name} (expected ``{file.stem}.YYYYMMDD_HHMMSS.bak``, "
            f"with the same kind of contents)."
        )
        sys.exit(1)
    if not apply_changes:
        console.print(
            f"[yellow]Dry-run.[/yellow] Would copy:\n"
            f"  [cyan]{source}[/cyan]\n  → [green]{file}[/green]"
        )
        if file.exists():
            console.print(
                "  (current file would be sidecar-backed-up first.)"
            )
        console.print("\nRe-run with [cyan]--apply[/cyan] to commit.")
        return
    # Backup the current live file before overwriting it so the user
    # can undo the restore via another ``sidecar restore`` call.
    if file.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        live_backup = unique_path(file.with_suffix(f".{stamp}.bak"))
        try:
            shutil.copy2(file, live_backup)
        except OSError as e:
            from ._errors import humanize_oserror
            err_console.print(
                f"[red]Aborted:[/red] {humanize_oserror(e, action='back up the current file')}"
            )
            sys.exit(1)
        console.print(f"[dim]Saved current file as {live_backup.name}[/dim]")
    try:
        atomic_write_bytes(file, source.read_bytes())
    except OSError as e:
        from ._errors import humanize_oserror
        err_console.print(
            f"[red]Aborted:[/red] {humanize_oserror(e, action='restore the sidecar')}"
        )
        sys.exit(1)
    console.print(f"[green]✓[/green] Restored {file.name} from {source.name}.")


# ─── diff (compare backup to live tree) ──────────────────────────────────────


def _diff_index(root: Path, ignore=None) -> dict:
    """``{matching key: (relative path, (size, whole-second mtime))}`` for every
    file under *root*. Keys match as paths do here (any letter case on
    Windows); a linked folder isn't entered. A plain walk: a backup holds
    hundreds of thousands of files, and a Path for each took most of a minute.
    *ignore* is as for ``copy_tree``."""
    import os

    idx: dict = {}
    pending = [("", os.fspath(root))]
    while pending:
        prefix, folder = pending.pop()
        try:
            with os.scandir(folder) as entries:
                if ignore:
                    entries = list(entries)
                    skip = ignore(folder, [e.name for e in entries])
                    entries = [e for e in entries if e.name not in skip]
                for entry in entries:
                    rel = prefix + entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append((rel + os.sep, entry.path))
                        elif entry.is_file():
                            st = entry.stat()
                            idx[os.path.normcase(rel)] = (rel, (st.st_size, int(st.st_mtime)))
                    except OSError:
                        pass
        except OSError:
            pass
    return idx


def _diff_changed(live: tuple, saved: tuple) -> bool:
    # FAT drives keep times to two seconds.
    return live[0] != saved[0] or abs(live[1] - saved[1]) > 2


def _diff_order(key: str) -> list:
    """Sort as paths sort: folder by folder, then by name."""
    import os

    return key.split(os.sep)


@cli.command("diff")
@click.argument("backup_folder", type=click.Path(exists=True, file_okay=False))
@click.option("--component", default=None,
              help="Limit the diff to one component. Same names as "
                   "`backup create --include` (roms, databases, media, etc.).")
def diff(backup_folder, component):
    """Compare a spindoctor-backup-… folder against the live cabinet tree.

    \b
    Lists which files have been added, deleted, or modified in each
    backed-up component since the snapshot was taken. A component whose old
    folder is gone is compared with the one in your settings. Comparison is by
    file size and modification time (fast; no full hash). Useful for
    answering "what changed since last week?" without manually diffing
    folders.

    \b
    Examples:
      spindoctor diff E:\\Backups\\spindoctor-backup-20260101_120000
      spindoctor diff E:\\Backups\\spindoctor-backup-20260101_120000 --component databases
    """
    from .backup import COMPONENTS, normalize_components, not_copied, read_manifest, resolve_snapshot_path

    config = _cfg()
    backup_root = Path(backup_folder).expanduser()
    try:
        manifest = read_manifest(backup_root)
    except (OSError, ValueError) as exc:
        err_console.print(f"[red]Could not read manifest:[/red] {exc}")
        sys.exit(1)

    items = manifest.get("items", [])
    if component:
        try:
            wanted = normalize_components([component])
        except ValueError:
            wanted = [component]
        items = [i for i in items if i.get("component") in wanted]
        if not items:
            err_console.print(
                f"[yellow]No component '{component}' in this backup.[/yellow] "
                f"Available: {', '.join(i['component'] for i in manifest.get('items', []))}"
            )
            sys.exit(1)

    console.print(
        Panel(
            f" diff  backup: {backup_root.name} ",
            style="bold blue",
        )
    )
    ts = manifest.get("timestamp", "unknown")
    console.print(f"Backup taken: [dim]{ts}[/dim]\n")

    grand_added = grand_deleted = grand_modified = 0
    incomplete = False

    for item in items:
        comp = item.get("component", "?")
        live_str = item.get("src", "")
        snap_str = item.get("dest", "")

        live_root = Path(live_str) if live_str else None
        snap_root = resolve_snapshot_path(backup_root, comp, snap_str)

        console.print(f"[bold cyan]{comp}[/bold cyan]")

        if comp in COMPONENTS and not (live_root and live_root.exists()):
            now = COMPONENTS[comp].source_resolver(config)
            if now and Path(now).exists():
                console.print(f"  [dim]{escape(live_str)} is gone, so this is compared with {escape(str(now))}[/dim]")
                live_root = Path(now)

        if not live_root or not live_root.exists():
            incomplete = True
            console.print(f"  [yellow]Live path not found:[/yellow] {live_root}")
            console.print()
            continue
        if not snap_root or not snap_root.exists():
            incomplete = True
            console.print(f"  [yellow]Backup path not found:[/yellow] {snap_root}")
            console.print()
            continue

        live_idx = _diff_index(live_root, not_copied(comp, item.get("without") or ()))
        snap_idx = _diff_index(snap_root)

        live_keys = set(live_idx)
        snap_keys = set(snap_idx)

        added = [live_idx[k][0] for k in sorted(live_keys - snap_keys, key=_diff_order)]
        deleted = [snap_idx[k][0] for k in sorted(snap_keys - live_keys, key=_diff_order)]
        modified = [live_idx[k][0] for k in sorted(live_keys & snap_keys, key=_diff_order)
                    if _diff_changed(live_idx[k][1], snap_idx[k][1])]

        if not added and not deleted and not modified:
            console.print("  [green]No changes.[/green]")
        else:
            for k in added:
                console.print(f"  [green]+[/green] {k}")
            for k in deleted:
                console.print(f"  [red]−[/red] {k}")
            for k in modified:
                console.print(f"  [yellow]~[/yellow] {k}")

        count_parts = []
        if added:
            count_parts.append(f"[green]{len(added)} added[/green]")
        if deleted:
            count_parts.append(f"[red]{len(deleted)} deleted[/red]")
        if modified:
            count_parts.append(f"[yellow]{len(modified)} modified[/yellow]")
        if count_parts:
            console.print(f"  → {', '.join(count_parts)}")
        console.print()

        grand_added += len(added)
        grand_deleted += len(deleted)
        grand_modified += len(modified)

    total = grand_added + grand_deleted + grand_modified
    if incomplete:
        console.print("[yellow]Comparison incomplete: some paths were unavailable.[/yellow]")
    if total == 0 and not incomplete:
        console.print("[green]✓ No differences found.[/green]")
    elif total:
        console.print(
            f"Total: [green]{grand_added} added[/green]  "
            f"[red]{grand_deleted} deleted[/red]  "
            f"[yellow]{grand_modified} modified[/yellow]"
        )


# ─── migrate (move library to a new drive) ────────────────────────────────────

@cli.command("migrate")
@click.option("--target", type=click.Path(file_okay=False), default=None,
              help="Destination root folder on the new drive. New per-component "
                   "subfolders (Games/, HyperSpin/, ...) are created underneath. "
                   "One that already holds files stops the whole run.")
@click.option("--include", default="all",
              help="Comma-separated components to migrate. Choices: "
                   "roms, hyperspin, emulators, rocketlauncher, ledblinky, all. "
                   "Aliases: games→roms, media/data/databases→hyperspin. "
                   "Default: all.")
@click.option("--systems", multiple=True,
              help="System to copy (only applies to --include roms, and needs "
                   "--keep-source). Repeat it for more, or separate them with commas; "
                   "a system with a comma in its name needs its own --systems. "
                   "A move takes the whole games folder: "
                   "SpinDoctor looks for every system in one place.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the migration. Without this flag, prints a dry-run plan.")
@click.option("--keep-source", is_flag=True,
              help="Copy instead of move — leaves the source intact. Pair with "
                   "--verify for a safe-then-delete-by-hand workflow.")
@click.option("--verify", is_flag=True,
              help="SHA1-verify each file after copy. Needs --keep-source: a move "
                   "compares only names, sizes, and dates before it deletes the originals.")
@click.option("--no-update-config", is_flag=True,
              help="Don't rewrite ~/.spindoctor/config.json with the new paths.")
@click.option("--preserve-names", is_flag=True,
              help="Keep each component's original folder name at the target "
                   "(e.g. D:\\MyArcade\\HS lands at <target>/HS). "
                   "Default: standardized names — Games, HyperSpin, Emulators, "
                   "RocketLauncher, LEDBlinky.")
@click.option("--undo", "undo_path", default=None,
              help="Manifest to reverse: its path, or its file name from "
                   "--list-manifests. Use 'latest' to undo the most recent migration. "
                   "Stops without changing anything when the moved files can't be "
                   "found. Deletes a --keep-source copy only while the originals are "
                   "still there and the settings don't use the copy.")
@click.option("--list-manifests", is_flag=True,
              help="List the migration and fix-paths manifests on disk and exit.")
@click.option("--json", "as_json", is_flag=True,
              help="With --list-manifests, print each one's name and what it did as JSON.")
@click.option("--verbose", is_flag=True,
              help="Print each component's folder as it is moved or copied, and every path that changes in a "
                   "settings file.")
def migrate(target, include, systems, apply_changes, keep_source, verify,
            no_update_config, preserve_names, undo_path, list_manifests, as_json, verbose):
    """Migrate the library to a new drive.

    \b
    Move (or copy) ROMs, HyperSpin, Emulators, RocketLauncher, and LEDBlinky
    folders to a new drive in one shot. A move also updates
    ~/.spindoctor/config.json, and the paths of emulators, ROMs, and PC games in
    the settings files of RocketLauncher, HyperSpin, and LEDBlinky, which are
    backed up first. Every applied migration writes a manifest you can undo.

    \b
    If you moved the library yourself, or its drive letter changed, use
    spindoctor fix-paths instead.

    \b
    Examples:
      # See what would move (dry run, every component)
      spindoctor migrate --target E:\\NewCab

      # Move everything and update config
      spindoctor migrate --target E:\\NewCab --apply

      # Move only the ROMs and HyperSpin folder
      spindoctor migrate --target E:\\NewCab --include roms,hyperspin --apply

      # Aliases — these are equivalent to --include roms,hyperspin
      spindoctor migrate --target E:\\NewCab --include games,media --apply

      # Copy only specific systems' ROMs (the originals and settings stay)
      spindoctor migrate --target E:\\NewCab --include roms --keep-source \\
          --systems "MAME,Sony Playstation 3" --apply

      # Safe copy + verify (keeps the original intact)
      spindoctor migrate --target E:\\NewCab --apply --keep-source --verify

      # Reverse the most recent migration
      spindoctor migrate --undo latest
      spindoctor migrate --list-manifests
    """
    from .migrate import (
        MIGRATIONS_DIR, apply_migration, describe_manifest, find_manifest,
        format_bytes, free_bytes, links_to_old_places, list_runs, normalize_components,
        paths_to_change, plan_migration, space_needed, stays_behind, target_folder, undo_migration,
    )
    from .fix_paths import RECORD_PREFIX, fix_command

    # ── --list-manifests ──────────────────────────────────────────────────────
    if list_manifests:
        manifests = list_runs()
        if as_json:
            import json as _json
            click.echo(_json.dumps([{"name": m.name, "run": describe_manifest(m)} for m in manifests]))
            return
        if not manifests:
            console.print(f"[yellow]No migration manifests under {MIGRATIONS_DIR}.[/yellow]")
            return
        tbl = Table(title="Migration manifests", box=box.SIMPLE)
        tbl.add_column("Manifest", style="cyan")
        tbl.add_column("Target")
        tbl.add_column("Mode")
        for m in manifests:
            try:
                import json as _json
                data = _json.loads(m.read_text(encoding="utf-8"))
                if m.name.startswith(RECORD_PREFIX):
                    tbl.add_row(m.name, ", ".join(escape(new) for _old, new in data["paths"]), "fix paths")
                    continue
                mode = "copy" if data.get("keep_source") else "move"
                tbl.add_row(m.name, data.get("target_root", ""), mode)
            except (OSError, ValueError, KeyError, TypeError):
                tbl.add_row(m.name, "[red]?[/red]", "[red]?[/red]")
        console.print(tbl)
        return

    # ── --undo ────────────────────────────────────────────────────────────────
    if undo_path:
        manifest = find_manifest(undo_path)
        if not manifest:
            if undo_path == "latest":
                err_console.print("[red]No migration manifests to undo.[/red]")
            else:
                err_console.print(f"[red]Manifest not found:[/red] {undo_path}")
            sys.exit(1)
        if manifest.name.startswith(RECORD_PREFIX):
            _undo_fix_paths(manifest)
            return
        console.print(f"[blue bold]Undo migration[/blue bold]: {manifest.name}")
        console.print(f"  {escape(describe_manifest(manifest))}")
        before = _cfg()
        summary = undo_migration(manifest)
        if summary.get("moved_nothing") and not summary["errors"]:
            console.print("  That run moved nothing, so there was nothing to undo. Older migrations stay as they are.")
            return
        if not summary["errors"] or summary["moves_reverted"] or summary["destinations_removed"]:
            console.print(
                f"  [green]+[/green] reverted {summary['moves_reverted']} move(s), "
                f"removed {summary['destinations_removed']} copied destination(s)"
            )
        if summary["config_restored"]:
            console.print("  [green]+[/green] config points at the old folders again")
        if summary.get("paths_changed"):
            console.print(f"  [green]+[/green] changed {summary['paths_changed']} path(s) back in settings files")
        for leftover in summary.get("leftovers", []):
            console.print(f"  [yellow]![/yellow] {escape(leftover)}")
        for err in summary["errors"]:
            console.print(f"  [red]✗[/red] {escape(err)}")
        _print_old_paths(before.rocketlauncher_dir, summary.get("reverted", []), "new")
        _print_hyperspin_old_paths(before.hyperspin_dir, summary.get("reverted", []), "the new")
        _print_some("These settings files couldn't be changed:", summary.get("paths_failed", []), style="red")
        if summary["errors"] or summary.get("paths_failed"):
            sys.exit(1)
        return

    # ── plan / apply path ─────────────────────────────────────────────────────
    if not target:
        err_console.print(
            "[red]--target is required (unless using --undo or --list-manifests).[/red]"
        )
        sys.exit(1)

    config = _cfg()
    target_root = target_folder(target)

    try:
        components = normalize_components(include.split(","))
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)

    if not components:
        err_console.print("[red]--include resolved to no components.[/red]")
        sys.exit(1)

    systems_filter = None
    if systems:
        systems_filter = [
            name.strip() for given in systems
            # A whole name first: one can have a comma in it.
            for name in ([given] if (Path(config.roms_dir or ".") / given.strip()).is_dir() else given.split(","))
            if name.strip()
        ]
        if "roms" not in components:
            console.print(
                "[yellow]--systems only filters the 'roms' component; "
                "ignoring for everything else.[/yellow]"
            )

    console.print(Panel(f" migrate → {target_root} ", style="bold blue"))
    console.print(f"Components: [cyan]{', '.join(components)}[/cyan]")
    if systems_filter:
        console.print(f"Systems filter (roms only): [cyan]{', '.join(systems_filter)}[/cyan]")

    plan = plan_migration(
        config, target_root, components, systems_filter,
        preserve_names=preserve_names, keep_source=keep_source,
    )

    for note in plan.notes:
        console.print(f"  [dim]{note}[/dim]")

    if plan.refused:
        for reason in plan.refused:
            err_console.print(f"[red]Refused:[/red] {escape(reason)}")
        sys.exit(1)

    if plan.skipped:
        console.print("\n[yellow]Skipped:[/yellow]")
        for s in plan.skipped:
            console.print(f"  [dim]· {s}[/dim]")

    if plan.empty:
        console.print("\n[green]Nothing to migrate.[/green]")
        return

    console.print(_transfer_plan_table(plan.moves, "Migration plan"))

    total = plan.total_bytes
    console.print(f"Total to transfer: [bold]{format_bytes(total)}[/bold]")
    needed = space_needed(plan, keep_source)
    if needed < total:
        console.print(f"Space needed: {format_bytes(needed)}. Folders already on that drive are only renamed.")
    free = free_bytes(target_root)
    if free:
        enough = free > needed or not needed
        marker = "[green]✓[/green]" if enough else "[red]✗[/red]"
        console.print(f"Free at target: {format_bytes(free)} {marker}")
        if not enough and apply_changes:
            err_console.print(
                "[red]Aborted:[/red] target drive does not have enough free space."
            )
            sys.exit(1)

    if plan.config_updates and not no_update_config and not keep_source:
        console.print("\nConfig updates that will be applied:")
        for k, v in plan.config_updates.items():
            console.print(f"  [cyan]{k}[/cyan] → {v}")
        for system, folder in plan.rom_path_updates.items():
            console.print(f"  [cyan]ROM folder of {escape(system)}[/cyan] → {escape(folder)}")
    elif keep_source:
        console.print("\n[dim]--keep-source: config will NOT be updated.[/dim]")
    if not keep_source:
        paths = paths_to_change(config, [(m.src, m.dest) for m in plan.moves])
        if paths.changes:
            console.print(f"\nPaths in settings files that will be changed too, after a backup: {len(paths.changes)}, "
                          f"in {len(paths.files)} file(s)", highlight=False)
            _print_path_changes(paths, every_line=verbose)
        if paths.left_alone:
            _print_some("Paths in settings files that stay as they are:", paths.left_alone, style="bold")
        _print_some("These settings files can't be read, so their paths won't be changed:", paths.unread)
    if not systems_filter:
        _print_some("Stays where it is:", stays_behind(plan, config), style="bold", most=30)
    if verify and not keep_source:
        console.print("[yellow]--verify only checks copies made with --keep-source, so this move doesn't use it.[/yellow] "
                      "A move compares names, sizes, and dates before it deletes the originals.")

    if not apply_changes:
        console.print(
            "\n[yellow]Dry-run.[/yellow] Re-run with [cyan]--apply[/cyan] to execute."
        )
        return

    # ── execute ───────────────────────────────────────────────────────────────
    with _make_progress(bold=True, count=True, elapsed=True) as progress:
        task = progress.add_task("Migrating", total=len(plan.moves))

        def _cb(move, status):
            if status == "start":
                progress.update(task, description=f"Migrating {move.component}: {Path(move.src).name}")
                if verbose:
                    action = "copying" if keep_source else "moving"
                    progress.console.print(f"[dim]\\[verbose] {action} {escape(f'{move.src} → {move.dest}')}[/dim]")
            elif status == "done":
                progress.update(task, advance=1)

        try:
            manifest = apply_migration(
                plan,
                keep_source=keep_source,
                verify=verify,
                update_config=not no_update_config,
                progress_cb=_cb,
            )
        except (FileExistsError, RuntimeError, OSError) as e:
            from ._errors import humanize_oserror
            msg = humanize_oserror(e, action="migrate the library") if isinstance(e, OSError) else str(e)
            err_console.print(f"[red]Aborted:[/red] {msg}")
            if plan.record is None:
                err_console.print("Nothing was moved, so there is nothing to undo.")
            elif keep_source:
                err_console.print("Some folders were copied before that. Delete those copies before you try again: "
                                  f"spindoctor migrate --undo {plan.record.name}")
            else:
                err_console.print("Some folders were moved before that. Put them back with "
                                  f"spindoctor migrate --undo {plan.record.name}, or run the same migration "
                                  "again to move the rest.")
            sys.exit(1)

    console.print(f"\n[green]✓[/green] Migration complete. Manifest: {manifest}")
    console.print(
        f"  Run [cyan]spindoctor migrate --undo {manifest}[/cyan] to revert."
    )
    for leftover in plan.leftovers:
        console.print(f"[yellow]{escape(leftover)}[/yellow]")
    if keep_source and (plan.config_updates or plan.rom_path_updates):
        console.print("\nEverything still uses the old folders. To use the copy, run this, or fill in each pair of "
                      "folders on the Migration page under \"Fix paths\":", highlight=False)
        console.print(f"  {escape(fix_command([(m.src, m.dest) for m in plan.moves]))} --apply",
                      highlight=False, soft_wrap=True)
    elif no_update_config and (plan.config_updates or plan.rom_path_updates):
        console.print("\nSpinDoctor's settings still name the old folders. To use the moved folders, change these on "
                      "the Setup page and save, or run:", highlight=False)
        for key, folder in plan.config_updates.items():
            console.print(f'  spindoctor config set {key} "{escape(folder)}"', highlight=False, soft_wrap=True)
        for system, folder in plan.rom_path_updates.items():
            console.print(f'  spindoctor config system set "{escape(system)}" --rom-path "{escape(folder)}"',
                          highlight=False, soft_wrap=True)
    if not keep_source:
        moved = [(m.src, m.dest) for m in plan.moves]
        if plan.paths_changed:
            console.print(f"Changed {plan.paths_changed} path(s) in settings files. The files as they were are in "
                          f"{escape(str(plan.paths_backup))}", highlight=False, soft_wrap=True)
        links = links_to_old_places(moved)
        if links:
            console.print("\n[yellow]These links still lead to the old folder. Delete each one and make it again:[/yellow]")
            for link, should_be in links[:20]:
                console.print(f"  {escape(link)} → {escape(should_be)}")
            if len(links) > 20:
                console.print(f"  and {len(links) - 20} more")
        _print_old_paths(config.rocketlauncher_dir, moved, "old")
        _print_hyperspin_old_paths(config.hyperspin_dir, moved, "the old")
        if plan.paths_failed:
            _print_some("These settings files couldn't be changed:", plan.paths_failed, style="red")
            sys.exit(1)


# ─── fix-paths ───────────────────────────────────────────────────────────────

@cli.command("fix-paths")
@click.option("--from", "old_folders", multiple=True, metavar="FOLDER",
              help="The old folder, such as D:\\Arcade, or a whole drive, such as D:. Repeat it, with a --to for "
                   "each, to change several at once.")
@click.option("--to", "new_folders", multiple=True, metavar="FOLDER",
              help="The folder or drive that it is now.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Change the files. Without this flag, lists every line that would change.")
@click.option("--undo", "undo_path", default=None,
              help="Take back a run: 'latest', or a file name from migrate --list-manifests. A path that was "
                   "changed again since stays as it is.")
def fix_paths_cmd(old_folders, new_folders, apply_changes, undo_path):
    """Change an old folder or drive letter in every settings file that names it.

    \b
    For a library that you moved yourself, or whose drive letter changed. It
    moves no files. Changes the paths in:
      - SpinDoctor's own settings
      - HyperSpin: Settings\\*.ini, Menu\\*\\Settings.ini, and the Startup Script
      - RocketLauncher: Settings (Global Emulators.ini, and each system's
        Emulators.ini and Games.ini), and the modules, with PCLauncher's games
      - LEDBlinky: Settings.ini

    \b
    Every file is backed up first. Only whole folder names count: D:\\Arcade
    doesn't match D:\\Arcade2. Paths that start with ..\\ stay as they are, and
    so do other folders; both are listed.

    \b
    Examples:
      spindoctor fix-paths --from D:\\Arcade --to E:\\NewCab
      spindoctor fix-paths --from D: --to E: --apply
      spindoctor fix-paths --undo latest
    """
    from .fix_paths import RECORD_PREFIX, apply_paths, list_records, plan_paths, whole_folder
    from .migrate import find_manifest

    if undo_path:
        records = list_records()
        record = (records[-1] if records else None) if undo_path == "latest" else find_manifest(undo_path)
        if record is None:
            err_console.print("[red]No fix-paths run to undo.[/red]" if undo_path == "latest"
                              else f"[red]Manifest not found:[/red] {escape(undo_path)}")
            sys.exit(1)
        if not record.name.startswith(RECORD_PREFIX):
            err_console.print(f"[red]That isn't a fix-paths run.[/red] Use: spindoctor migrate --undo {record.name}")
            sys.exit(1)
        _undo_fix_paths(record)
        return

    if not old_folders or len(old_folders) != len(new_folders):
        err_console.print("[red]Give a --from and a --to, one of each for every folder that changed.[/red]")
        sys.exit(1)
    try:
        pairs = [(whole_folder(old), whole_folder(new)) for old, new in zip(old_folders, new_folders)]
    except ValueError as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)
    same = next((old for old, new in pairs if old.casefold() == new.casefold()), None)
    if same:
        err_console.print(f"[red]The old and the new folder are the same:[/red] {same}")
        sys.exit(1)

    config = _cfg()
    if config.load_error:
        err_console.print(f"[red]{escape(config.load_error)}[/red]")
        sys.exit(1)
    for old, new in pairs:
        _print_as_is(f"{old} → {new}", style="bold blue")
        if not os.path.isdir(new):
            _print_as_is(f"{new} doesn't exist. Connect the drive it is on, or check the spelling.", style="yellow")
        if os.path.isdir(old):
            _print_as_is(f"{old} is still there. This only changes paths, and moves no files.", style="yellow")
    plan = plan_paths(config, pairs)

    if plan.settings:
        console.print("\n[cyan]SpinDoctor's settings[/cyan]")
        for setting in plan.settings:
            _print_as_is(f"  {setting.name}: {setting.old} → {setting.new}")
    if plan.changes:
        console.print()
        _print_path_changes(plan, every_line=True)
    _print_some("Left as they are:", plan.left_alone, style="bold", most=20)
    console.print("\n[dim]Not checked: the emulators' own settings, scripts such as .bat and .ahk files, and "
                  "shortcuts.[/dim]")
    _print_some("Not checked, because they can't be found or read:", plan.missing + plan.unread)

    if not plan.changes and not plan.settings:
        console.print("\n[yellow]No setting that could be checked names the old folder.[/yellow]"
                      if plan.missing or plan.unread else "\n[green]No setting names the old folder.[/green]")
    elif not apply_changes:
        count = _paths_count(len(plan.changes), len(plan.files), len(plan.settings))
        console.print(f"\n[yellow bold][DRY RUN][/yellow bold] {count} would change. Close HyperSpin and "
                      "RocketLauncher, then re-run with [cyan]--apply[/cyan].", highlight=False)
    else:
        from ._errors import humanize_oserror

        try:
            result = apply_paths(plan, config)
        except OSError as e:
            err_console.print(f"[red]Nothing was changed.[/red] {escape(humanize_oserror(e, action='fix the paths'))}")
            sys.exit(1)
        console.print(f"\n[green]✓[/green] Changed {_paths_count(result.values, result.files, result.settings)}.",
                      highlight=False)
        if result.backup:
            console.print(f"  The files as they were are in {escape(str(result.backup))}", highlight=False, soft_wrap=True)
        if result.record:
            console.print(f"  To take this back: [cyan]spindoctor fix-paths --undo {result.record.name}[/cyan]",
                          highlight=False, soft_wrap=True)
        _print_some("These couldn't be changed. Run the same command again when they are free:",
                    result.failed, style="red")
        if result.failed:
            sys.exit(1)
    if apply_changes and (plan.missing or plan.unread):
        sys.exit(1)


def _paths_count(values: int, files: int, settings: int) -> str:
    parts = [f"{values} path(s) in {files} file(s)"] if values else []
    parts += [f"{settings} of SpinDoctor's settings"] if settings else []
    return " and ".join(parts) or "nothing"


def _undo_fix_paths(record: Path) -> None:
    from .fix_paths import undo_paths
    from .migrate import describe_manifest

    _check_undo_record(record, "changes", "file", "key", "old", "new")
    console.print(f"[blue bold]Undo fix-paths[/blue bold]: {record.name}")
    console.print(f"  {escape(describe_manifest(record))}", highlight=False, soft_wrap=True)
    result = undo_paths(record)
    console.print(f"  [green]+[/green] changed {result.values} path(s) in settings files, and {result.settings} of "
                  "SpinDoctor's settings, back to what they were")
    if result.failed:
        _print_some("These couldn't be changed back. Undo again when they are free:", result.failed, style="red")
        sys.exit(1)


# ─── batch-edit / rename / clone ─────────────────────────────────────────────


def _print_edit_table(plan: dict, title: str) -> None:
    """Render a (game | field | before -> after) table from a plan dict."""
    tbl = Table(title=title, box=box.SIMPLE)
    tbl.add_column("Game", style="cyan", overflow="fold")
    tbl.add_column("Field")
    tbl.add_column("Before", style="yellow", overflow="fold")
    tbl.add_column("After", style="green", overflow="fold")
    for game_name in sorted(plan.keys(), key=str.lower):
        for field_name, (before, after) in plan[game_name].items():
            tbl.add_row(
                escape(game_name), field_name,
                escape(before) if before else "[dim](empty)[/dim]",
                escape(after) if after else "[dim](empty)[/dim]",
            )
    console.print(tbl)


@cli.command("batch-edit")
@_single_system_option("--system", "-s", required=False, default=None,
              help="System whose database to edit.")
@click.option("--all", "all_systems", is_flag=True,
              help="Edit every system's database. Merged wheels, the Toolkit, and the Main Menu "
                   "are left out.")
@click.option("--filter", "filters", multiple=True,
              help="Filter clause: name=*Mario*, genre=Action, year=1980-1989, "
                   "manufacturer=Nintendo, missing=rating. May be repeated.")
@click.option("--game", "-g", default=None,
              help="Edit only this game (its database name). With --filter, it must match that too.")
@click.option("--set", "set_clauses", multiple=True,
              help="Set a field: --set genre=Action. May be repeated.")
@click.option("--clear", "clear_fields", multiple=True,
              help="Clear a field: --clear rating. May be repeated.")
@click.option("--append", "append_clauses", multiple=True,
              help="Append text to a field: --append description=' (USA)'.")
@click.option("--prepend", "prepend_clauses", multiple=True,
              help="Prepend text to a field. May be repeated.")
@click.option("--from-csv", "csv_file", default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="Give each game its own values from a CSV: a 'game' column (the "
                   "database name) and one column per field (description, genre, year, "
                   "manufacturer, rating, players). An empty cell leaves the field alone.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the edit. Without this flag, dry-run only.")
@click.option("--report", "report_path", default=None, type=click.Path(dir_okay=False),
              help="Write a CSV preview to this path (game,field,before,after). Without a "
                   "change, it lists each matching game's fields, as --from-csv reads them. "
                   "With --all, a system column comes first.")
@click.option("--undo", "undo_manifest", default=None, type=click.Path(exists=True),
              help="Put back the fields this manifest's edit changed. One changed "
                   "again since keeps its value and is listed (exit code 1).")
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List edit manifests on disk and exit.")
@click.option("--output-dir", default=None, type=click.Path(),
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
def batch_edit(system, all_systems, filters, game, set_clauses, clear_fields, append_clauses,
               prepend_clauses, csv_file, apply_changes, report_path, undo_manifest,
               list_manifests_flag, output_dir):
    """Edit metadata fields across many games in one shot.

    \b
    --from-csv gives each game its own values instead: the CSV's first line
    names a 'game' column and the fields, and each row is one game.  A game
    not in the database is listed and left out (exit code 1); two rows for
    one game, or a column that isn't a field, stop it before anything is
    written.  Only the changed fields' text changes in the XML.

    \b
    Without --set, --clear, --append or --prepend, the games that match are
    listed and nothing is changed.  --all makes one undo manifest per system.

    \b
    Examples:
      spindoctor batch-edit --system MAME --filter genre=Action --set rating=5
      spindoctor batch-edit --system MAME --filter year=1980-1989 \\
                            --filter manufacturer=Capcom --set genre=Action --apply
      spindoctor batch-edit --system MAME --filter missing=rating --set rating=3
      spindoctor batch-edit --all --filter missing=genre --report no-genre.csv
      spindoctor batch-edit --system Doom --from-csv doom-details.csv --apply
      spindoctor batch-edit --undo ~/.spindoctor/edits/edit-20260428_120000.json
      spindoctor batch-edit --list-manifests
    """
    from .edit import (
        EDIT_DIR, EditChange, apply_batch_edit, build_filter,
        edit_manifest_summary, find_matching_games, list_edit_manifests,
        plan_batch_edit, undo_batch_edit, write_edit_report, write_games_report,
        write_systems_report,
    )

    config = _cfg()

    # ── --list-manifests ──────────────────────────────────────────────────────
    if list_manifests_flag:
        manifests = list_edit_manifests()
        if not manifests:
            console.print(
                f"[yellow]No edit manifests under {EDIT_DIR}.[/yellow]"
            )
            return
        tbl = Table(title="Batch-edit manifests", box=box.SIMPLE)
        tbl.add_column("Manifest", style="cyan")
        tbl.add_column("System")
        tbl.add_column("Games", justify="right")
        tbl.add_column("Changes", justify="right")
        for m in manifests:
            info = edit_manifest_summary(m)
            tbl.add_row(
                m.name,
                info["system"] or "[dim]?[/dim]",
                str(info["games"]),
                str(info["changes"]),
            )
        console.print(tbl)
        return

    # ── --undo ────────────────────────────────────────────────────────────────
    if undo_manifest:
        _check_config(config)
        manifest_path = Path(undo_manifest)
        _check_undo_record(manifest_path, "games", "game")
        console.print(f"Reverting {manifest_path.name}")
        results = undo_batch_edit(manifest_path, config)
        reverted = sum(1 for r in results if not r.skipped)
        skipped = sum(1 for r in results if r.skipped)
        console.print(
            f"[green]+[/green] reverted {reverted} game(s); "
            f"skipped {skipped}"
        )
        for r in results:
            if r.skipped and not r.changed_since:
                err_console.print(f"  [yellow]·[/yellow] {r.game_name} — {r.reason}")
            for field_name, (current, before) in r.changed_since.items():
                err_console.print(
                    f"  [yellow]·[/yellow] {escape(r.game_name)}: {field_name} was changed after "
                    f"this edit, so it stays {escape(repr(current))} (before the edit: "
                    f"{escape(repr(before))})"
                )
        if any(r.changed_since for r in results):
            err_console.print("The manifest keeps those fields, so they can still be undone "
                              "after the later change is.")
            sys.exit(1)
        return

    # ── plan path ─────────────────────────────────────────────────────────────
    if csv_file and (filters or game or set_clauses or clear_fields or append_clauses
                     or prepend_clauses):
        raise click.UsageError(
            "--from-csv gives each game its own values; use it without --filter, "
            "--game, --set, --clear, --append and --prepend."
        )
    if all_systems and (system or game or csv_file):
        raise click.UsageError("--all covers every system; use it without --system, --game and --from-csv.")
    if not system and not all_systems:
        err_console.print("[red]batch-edit needs --system NAME, or --all.[/red]")
        sys.exit(1)
    _check_config(config)

    if csv_file:
        _batch_edit_from_csv(config, system, Path(csv_file), apply_changes,
                             report_path, output_dir)
        return

    try:
        build_filter(system or "", filters)     # the same for every system
    except ValueError as e:
        err_console.print(f"[red]Bad --filter:[/red] {escape(str(e))}")
        sys.exit(1)

    changes: list[EditChange] = []
    try:
        for clause in set_clauses:
            key, value = clause.split("=", 1) if "=" in clause else (clause, "")
            changes.append(EditChange(field=key.strip().lower(), value=value, mode="set"))
        for fname in clear_fields:
            changes.append(EditChange(field=fname.strip().lower(), value="", mode="clear"))
        for clause in append_clauses:
            key, value = clause.split("=", 1) if "=" in clause else (clause, "")
            changes.append(EditChange(field=key.strip().lower(), value=value, mode="append"))
        for clause in prepend_clauses:
            key, value = clause.split("=", 1) if "=" in clause else (clause, "")
            changes.append(EditChange(field=key.strip().lower(), value=value, mode="prepend"))
    except ValueError as e:
        err_console.print(f"[red]Bad change spec:[/red] {e}")
        sys.exit(1)

    if not changes and not (filters or game or report_path):
        err_console.print(
            "[red]No changes specified. Use --set / --clear / --append / --prepend.[/red]"
        )
        sys.exit(1)

    systems = _resolve_systems(config, None, True, own_games=True) if all_systems else [system]
    matching = {name: find_matching_games(config, build_filter(name, filters)) for name in systems}
    if game:
        known = load_database(system, config.databases_dir).games()
        name = game if game in known else next((n for n in known if n.casefold() == game.casefold()), None)
        if name is None:
            err_console.print(f"[red]{escape(system)}'s database has no game named {escape(game)}.[/red] "
                              "Nothing was changed.")
            sys.exit(1)
        matching = {system: [g for g in matching[system] if g.name == name]}
    matching = {name: games for name, games in matching.items() if games}
    if not matching:
        console.print("[yellow]No games match the filter.[/yellow]")
        return

    out = Path(report_path) if report_path else None
    if not changes:
        for name, games in matching.items():
            _print_games_to_edit(name, games)
        if out:
            write_games_report(matching, out, with_system=all_systems)
            console.print(f"[dim]CSV report:[/dim] {out}")
        console.print("No change was given, so nothing is changed. "
                      "To change these games, add a field and its new value (--set genre=Action).")
        return

    plans = {name: plan for name, plan in
             ((name, plan_batch_edit(games, changes)) for name, games in matching.items()) if plan}
    if not plans:
        console.print("[yellow]Filter matched games but no fields would change.[/yellow]")
        return

    for name, plan in plans.items():
        console.print(Panel(
            f" batch-edit — {escape(name)}: {len(plan)} game(s), "
            f"{sum(len(v) for v in plan.values())} field change(s) ",
            style="bold blue",
        ))
        _print_edit_table(plan, title=f"{escape(name)} — pending edits")

    if out:
        if all_systems:
            write_systems_report(plans, out)
        else:
            write_edit_report(matching[system], changes, out)
        console.print(f"[dim]CSV report:[/dim] {out}")

    where = f" in {len(plans)} system(s)" if all_systems else ""
    if not apply_changes:
        console.print(
            f"\n[yellow]{sum(len(plan) for plan in plans.values())}[/yellow] game(s){where} would be edited. "
            f"Re-run with [cyan]--apply[/cyan] to write."
        )
        return

    out_path = Path(output_dir) if output_dir else None
    for name in plans:
        try:
            results, manifest = apply_batch_edit(
                config, name, matching[name], changes, output_dir=out_path,
            )
        except (OSError, ValueError) as e:
            if not all_systems:
                raise
            err_console.print(f"[red]{escape(name)} was not changed:[/red] {escape(str(e))}")
            _mark_failed()
            continue
        edited = sum(1 for r in results if not r.skipped)
        console.print(f"\n[green]+[/green] edited {edited} game(s)" + (f" on {escape(name)}" if all_systems else ""))
        for r in results:
            if r.skipped:
                console.print(f"  [dim]·[/dim] {escape(r.game_name)} — {r.reason}")
        if manifest:
            console.print(
                f"Manifest: {manifest.name}\n"
                f"  Run [cyan]spindoctor batch-edit --undo {manifest}[/cyan] to revert."
            )


def _print_games_to_edit(system: str, games: list) -> None:
    """``batch-edit`` without a change: what the matching games have now."""
    tbl = Table(title=f"{escape(system)}: {len(games)} matching game(s)", box=box.SIMPLE)
    tbl.add_column("Game", style="cyan", overflow="fold")
    fields = ("year", "genre", "manufacturer", "rating", "players")
    for field_name in fields:
        tbl.add_column(field_name.capitalize(), overflow="fold")
    for game in sorted(games, key=lambda g: g.name.lower()):
        tbl.add_row(escape(game.name), *(escape(getattr(game, f, "") or "") or "[dim](empty)[/dim]" for f in fields))
    console.print(tbl)


def _batch_edit_from_csv(config, system, csv_path: Path, apply_changes, report_path,
                         output_dir) -> None:
    """``batch-edit --from-csv``: each game's own field values from *csv_path*."""
    from difflib import get_close_matches
    from .edit import apply_csv_edit, plan_csv_edit, read_edit_csv, write_plan_report

    rows, problems = read_edit_csv(csv_path)
    db = load_database(system, config.databases_dir)
    games = db.games()
    plan: dict = {}
    matched: dict = {}
    unknown: list = []
    if not problems and not games:
        problems.append(f"{system} has no games in {db.xml_path}")
    if not problems:
        plan, matched, unknown, problems = plan_csv_edit(games, rows)
    if not problems and db.duplicate_names:
        problems.append(f"{db.xml_path} has more than one entry named "
                        + ", ".join(sorted(db.duplicate_names)) + "; remove the extra ones first")
    if problems:
        for problem in problems:
            err_console.print(f"[red]{escape(problem)}[/red]")
        err_console.print("[red]Nothing was changed.[/red]")
        sys.exit(1)

    changes = sum(len(v) for v in plan.values())
    console.print(Panel(
        f" batch-edit — {escape(system)} from {escape(csv_path.name)}: "
        f"{len(plan)} game(s), {changes} field change(s) ",
        style="bold blue",
    ))
    if plan:
        _print_edit_table(plan, title=f"{system} — pending edits")
    if unknown:
        by_description: dict[str, list[str]] = {}
        for name, game in games.items():
            by_description.setdefault((game.description or "").lower(), []).append(name)
        console.print(f"[yellow]{len(unknown)} game(s) in {escape(csv_path.name)} aren't in "
                      f"{escape(system)}'s database, so they're left out:[/yellow]")
        for line, name in unknown[:20]:
            hint = ""
            described = by_description.get(name.lower(), [])
            if len(described) == 1:
                hint = f" (it's the description of {described[0]}; 'game' takes the name)"
            else:
                near = get_close_matches(name, list(games), n=1, cutoff=0.8)
                if near:
                    hint = f" (did you mean {near[0]}?)"
            console.print(f"  [yellow]·[/yellow] line {line}: {escape(name + hint)}")
        if len(unknown) > 20:
            console.print(f"  [yellow]·[/yellow] … and {len(unknown) - 20} more")
    same = len(matched) - len(plan)
    if same:
        console.print(f"[dim]{same} game(s) already as the CSV has them.[/dim]")

    if report_path:
        out = Path(report_path)
        write_plan_report(plan, out)
        console.print(f"[dim]CSV report:[/dim] {out}")

    if not plan:
        console.print("[yellow]No fields would change.[/yellow]")
    elif not apply_changes:
        console.print(
            f"\n[yellow]{len(plan)}[/yellow] game(s) would be edited. "
            f"Re-run with [cyan]--apply[/cyan] to write."
        )
    else:
        out_path = Path(output_dir) if output_dir else None
        results, manifest = apply_csv_edit(
            config, system, [games[n] for n in plan], plan, csv_path.name,
            output_dir=out_path,
        )
        edited = sum(1 for r in results if not r.skipped)
        where = (out_path / "Databases" / system / f"{system}.xml") if out_path else db.xml_path
        console.print(f"\n[green]+[/green] edited {edited} game(s) in {escape(str(where))}")
        if manifest:
            console.print(
                f"Manifest: {manifest.name}\n"
                f"  Run [cyan]spindoctor batch-edit --undo {escape(str(manifest))}[/cyan] "
                f"to revert."
            )
    if unknown:
        sys.exit(1)


def _print_rename_table(plan, title: str) -> None:
    tbl = Table(title=title, box=box.SIMPLE)
    tbl.add_column("Kind", style="cyan")
    tbl.add_column("From", overflow="fold")
    tbl.add_column("To", overflow="fold")
    tbl.add_column("Note", style="dim", overflow="fold")
    for ch in plan.file_changes:
        src = escape(str(ch.src)) if ch.src else "[dim]—[/dim]"
        dest = escape(str(ch.dest)) if ch.dest else "[dim]—[/dim]"
        kind = ch.kind if not ch.media_type else f"{ch.kind} ({ch.media_type})"
        tbl.add_row(kind, src, dest, escape(ch.note))
    console.print(tbl)


def _do_rename_or_clone(*, clone: bool, system, game, to, display_name,
                        apply_changes, undo_manifest, list_manifests_flag,
                        output_dir, verbose: bool = False):
    from .edit import (
        CHANGED_SINCE, RENAME_DIR, apply_rename, list_rename_manifests, plan_rename,
        rename_manifest_summary, undo_rename,
    )

    config = _cfg()
    verb = "clone" if clone else "rename"

    if list_manifests_flag:
        manifests = list_rename_manifests()
        if not manifests:
            console.print(f"[yellow]No rename manifests under {RENAME_DIR}.[/yellow]")
            return
        tbl = Table(title="Rename / clone manifests", box=box.SIMPLE)
        tbl.add_column("Manifest", style="cyan")
        tbl.add_column("System")
        tbl.add_column("Old")
        tbl.add_column("New")
        tbl.add_column("Mode")
        tbl.add_column("Files", justify="right")
        for m in manifests:
            info = rename_manifest_summary(m)
            tbl.add_row(
                m.name,
                info["system"] or "[dim]?[/dim]",
                info["old"] or "",
                info["new"] or "",
                "clone" if info["clone"] else "rename",
                str(info["moves"]),
            )
        console.print(tbl)
        return

    if undo_manifest:
        _check_config(config)
        manifest_path = Path(undo_manifest)
        _check_undo_record(manifest_path, "moves", "src", "dest")
        console.print(f"Reverting {manifest_path.name}")
        reversed_changes = undo_rename(manifest_path, config)
        changed = [c for c in reversed_changes if c.note.startswith(CHANGED_SINCE)]
        undone = [c for c in reversed_changes if c not in changed]
        left = [c for c in undone if any(word in c.note for word in ("fail", "missing", "left as is"))]
        console.print(f"[green]+[/green] reverted {len(undone) - len(left)} change(s)")
        for c in changed:
            console.print(f"  [yellow]·[/yellow] {c.kind}: {escape(f'{c.src}: ' if c.src else '')}{escape(c.note)}")
        for c in left:
            where = f" {escape(str(c.src))}:" if c.kind == "names" else ""
            err_console.print(f"  [yellow]·[/yellow] {c.kind}:{where} {escape(c.note)}")
        if left:
            sys.exit(1)
        return

    if not system or not game or not to:
        err_console.print(f"[red]--system, --game, --to are all required for {verb}.[/red]")
        sys.exit(1)
    _check_config(config)

    try:
        plan = plan_rename(
            config, system, game, to,
            clone=clone,
            new_display_name=display_name or "",
        )
    except ValueError as e:
        err_console.print(f"[red]Cannot {verb}:[/red] {escape(str(e))}")
        sys.exit(1)

    console.print(Panel(
        f" {verb} — {system}: {game} -> {to} "
        + ("[cyan](clone — keeps original)[/cyan]" if clone else ""),
        style="bold blue",
    ))
    _print_rename_table(plan, title=f"Plan ({len(plan.file_changes)} change(s))")
    for line in plan.notes:
        console.print(f"[dim]· {escape(line)}[/dim]")
    for line in plan.warnings:
        console.print(f"[yellow]![/yellow] {escape(line)}")

    if not apply_changes:
        for line in plan.problems:
            err_console.print(f"[yellow]![/yellow] {escape(line)}")
        console.print(
            f"\n[yellow]Dry-run only.[/yellow] "
            f"Re-run with [cyan]--apply[/cyan] to {verb}."
        )
        return

    out_path = Path(output_dir) if output_dir else None
    try:
        applied, manifest = apply_rename(plan, config, output_dir=out_path)
    except (ValueError, RuntimeError, OSError) as e:
        from ._errors import humanize_oserror
        msg = humanize_oserror(e, action="apply the rename") if isinstance(e, OSError) else str(e)
        err_console.print(f"[red]Aborted:[/red] {escape(msg)}")
        if plan.manifest is not None:
            for line in plan.problems:
                err_console.print(f"[red]![/red] {escape(line)}")
            err_console.print("Part of it may be done already. To put everything back, run:\n"
                              f'  [cyan]spindoctor {verb} --undo "{escape(str(plan.manifest))}"[/cyan]',
                              soft_wrap=True)
        sys.exit(1)

    done = "done, except for what is listed last" if plan.problems else "complete"
    console.print(f"\n[green]+[/green] {verb} {done} — {len(applied)} change(s)")
    if verbose:
        for ch in applied:
            if ch.src and ch.dest:
                console.print(f"[dim]  {ch.kind}: {ch.src} → {ch.dest}[/dim]")
            elif ch.note:
                console.print(f"[dim]  {ch.kind}: {ch.note}[/dim]")
    if manifest:
        console.print(
            f"Manifest: {manifest.name}\n"
            f"  Run [cyan]spindoctor {verb} --undo {manifest}[/cyan] to revert."
        )
    if any(ch.name_edit in ("store", "line", "statistics") for ch in applied):
        console.print("Rebuild the Favorites, Recently Played, and Most Played wheels you use: "
                      "until then they start this game by its old name.")
    if plan.problems:
        for line in plan.problems:
            err_console.print(f"[red]![/red] {escape(line)}")
        sys.exit(1)


@cli.command("rename")
@_single_system_option("--system", "-s", default=None, help="System where the game lives.")
@click.option("--game", default=None, help="Existing ROM/DB name to rename.")
@click.option("--to", "to_name", default=None, help="New ROM/DB name.")
@click.option("--display-name", default=None,
              help="New <description> text. Defaults to the existing description.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the rename. Without this flag, dry-run only.")
@click.option("--undo", "undo_manifest", default=None, type=click.Path(exists=True),
              help="Reverse the rename described by this manifest.")
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List rename/clone manifests on disk and exit.")
@click.option("--output-dir", default=None, type=click.Path(),
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
@click.option("--verbose", is_flag=True,
              help="Print each file path moved / updated after the rename completes.")
def rename_cmd(system, game, to_name, display_name, apply_changes, undo_manifest,
               list_manifests_flag, output_dir, verbose):
    """Rename a game's ROM, DB entry, and every media file in one shot.

    \b
    A .cue, .gdi or .m3u in the ROM folder that names a renamed file names
    the new one afterwards.

    Favorites, play statistics, genre lists, RocketLauncher's Games.ini,
    module settings, fades, and bezels take the new name too. The install
    folder of a PC game keeps its name, because its settings start it there.

    \b
    Examples:
      spindoctor rename --system MAME --game "1942" --to "1942 (USA)"
      spindoctor rename --system MAME --game "1942" --to "1942 (USA)" \\
                        --display-name "1942 (USA)" --apply
      spindoctor rename --undo ~/.spindoctor/renames/rename-20260428_120000.json
      spindoctor rename --list-manifests
    """
    _do_rename_or_clone(
        clone=False,
        system=system, game=game, to=to_name, display_name=display_name,
        apply_changes=apply_changes, undo_manifest=undo_manifest,
        list_manifests_flag=list_manifests_flag, output_dir=output_dir,
        verbose=verbose,
    )


@cli.command("clone")
@_single_system_option("--system", "-s", default=None, help="System where the game lives.")
@click.option("--game", default=None, help="Existing ROM/DB name to duplicate.")
@click.option("--to", "to_name", default=None, help="Name for the duplicate.")
@click.option("--display-name", default=None,
              help="<description> text for the new entry.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Execute the clone. Without this flag, dry-run only.")
@click.option("--undo", "undo_manifest", default=None, type=click.Path(exists=True),
              help="Reverse the clone described by this manifest.")
@click.option("--list-manifests", "list_manifests_flag", is_flag=True,
              help="List rename/clone manifests on disk and exit.")
@click.option("--output-dir", default=None, type=click.Path(),
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
@click.option("--verbose", is_flag=True,
              help="Print each file path copied / updated after the clone completes.")
def clone_cmd(system, game, to_name, display_name, apply_changes, undo_manifest,
              list_manifests_flag, output_dir, verbose):
    """Duplicate a game (ROM, DB entry, all media) under a new name.

    \b
    A copied .cue, .gdi or .m3u names the copied files.

    \b
    Examples:
      spindoctor clone --system MAME --game "1942" --to "1942 (Hack)"
      spindoctor clone --system MAME --game "1942" --to "1942 (Hack)" \\
                       --display-name "1942 (Speed Hack)" --apply
      spindoctor clone --undo ~/.spindoctor/renames/rename-20260428_120000.json
      spindoctor clone --list-manifests
    """
    _do_rename_or_clone(
        clone=True,
        system=system, game=game, to=to_name, display_name=display_name,
        apply_changes=apply_changes, undo_manifest=undo_manifest,
        list_manifests_flag=list_manifests_flag, output_dir=output_dir,
        verbose=verbose,
    )


# ─── game (wheel manager) ─────────────────────────────────────────────────────

@cli.group("game")
def game_group():
    """List, remove, or reorder individual games within a system's wheel database."""


def _wheel_to_edit(system: str, config: Config):
    """*system*'s database, for a command that changes it."""
    from .database import DuplicateGameNameError

    db = load_database(system, config.databases_dir)
    try:
        db.ensure_writable()
    except DuplicateGameNameError as exc:
        raise click.ClickException(str(exc)) from exc
    return db


@game_group.command("list")
@_single_system_option("--system", "-s", required=True, help="System whose games to list.")
@click.option("--verbose", "-v", is_flag=True,
              help="Show full metadata (year, manufacturer, genre, enabled).")
def game_list_cmd(system, verbose):
    """List all games in a system's wheel database with their position.

    \b
    Examples:
      spindoctor game list --system "Nintendo 64"
      spindoctor game list --system MAME --verbose
    """
    config = _checked_cfg()
    db = load_database(system, config.databases_dir)
    games = list(db.iter_xml_order())
    if not games:
        console.print(f"[yellow]No games found in {system}.[/yellow]")
        return
    console.print(f"\n[blue bold]{system}[/blue bold]  ({len(games)} games)\n")
    console.print(f"  [dim]Database:[/dim] {db.xml_path}\n")
    if verbose:
        for i, g in enumerate(games, 1):
            console.print(
                f"  [cyan]{i:>4}[/cyan]  {escape(g.name)}\n"
                f"        [dim]Description:[/dim] {escape(g.description)}\n"
                f"        [dim]Year:[/dim] {escape(g.year)}  "
                f"[dim]Manufacturer:[/dim] {escape(g.manufacturer)}  "
                f"[dim]Genre:[/dim] {escape(g.genre)}  "
                f"[dim]Enabled:[/dim] {escape(g.enabled)}"
            )
    else:
        for i, g in enumerate(games, 1):
            console.print(
                f"  [cyan]{i:>4}[/cyan]  {escape(g.name)}"
                + (f"  [dim]{escape(g.description)}[/dim]" if g.description and g.description != g.name else "")
            )


@game_group.command("remove")
@_single_system_option("--system", "-s", required=True, help="System to remove the game from.")
@click.argument("game_name")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the removal. Without this flag, dry-run only.")
@click.option("--verbose", "-v", is_flag=True,
              help="Show full game metadata and file path before removing.")
@click.option("--remove-pclauncher", "remove_pclauncher", is_flag=True,
              help="Also delete the PCLauncher per-game INI from "
                   "Modules/PCLauncher/<system>/<game>.ini, after a backup. "
                   "No-op if the file does not exist or rocketlauncher_dir is not set.")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
def game_remove_cmd(system, game_name, apply_changes, verbose, remove_pclauncher, output_dir):
    """Remove a specific game from a system's wheel database.

    Removes the <game> entry from the system XML.  The ROM and media files
    are NOT deleted — use this when you want the game gone from the wheel
    but keep the files on disk.  update-db and add-pc-system add a game
    whose files are there again, unless it is on the ignore list
    (spindoctor ignore add).

    For PC systems (those that use per-game PCLauncher INIs) pass
    --remove-pclauncher to also delete the matching INI from
    Modules/PCLauncher/<system>/<game>.ini.  Without this flag the INI is
    left on disk and RocketLauncher will still find the game on next scan.

    \b
    Examples:
      spindoctor game remove --system "Nintendo 64" "1080 Snowboarding"
      spindoctor game remove --system MAME "1942" --apply
      spindoctor game remove --system MAME "1942" --apply --verbose
      spindoctor game remove --system "PC Games" "Peglin" --remove-pclauncher --apply
    """
    config = _checked_cfg()

    _print_dry_run(apply_changes)

    db = _wheel_to_edit(system, config)
    game = db.get(game_name)
    if game is None:
        console.print(f"[red]Game not found:[/red] {escape(game_name)} in {escape(system)}")
        raise SystemExit(1)

    # Determine position for verbose output.
    games_ordered = list(db.iter_xml_order())
    position = next((i + 1 for i, g in enumerate(games_ordered) if g.name == game_name), "?")

    console.print(f"\n[blue bold]{system}[/blue bold]")
    console.print(f"  [dim]Database:[/dim] {db.xml_path}")

    if verbose:
        console.print(
            f"\n  [red]−[/red] #{position}  {escape(game.name)}\n"
            f"      [dim]Description:[/dim] {escape(game.description)}\n"
            f"      [dim]Year:[/dim] {escape(game.year)}  "
            f"[dim]Manufacturer:[/dim] {escape(game.manufacturer)}  "
            f"[dim]Genre:[/dim] {escape(game.genre)}  "
            f"[dim]Enabled:[/dim] {escape(game.enabled)}"
        )
    else:
        console.print(f"  [red]−[/red] #{position}  {escape(game_name)}")

    # Resolve the PCLauncher INI path (only if --remove-pclauncher was passed).
    pclauncher_ini: "Optional[Path]" = None
    if remove_pclauncher and output_dir:
        console.print(
            "  [dim]--output-dir stages the database only; the live PCLauncher INI is preserved.[/dim]"
        )
    elif remove_pclauncher:
        rl_dir = getattr(config, "rocketlauncher_dir", "") or ""
        if rl_dir:
            from .rocketlauncher import _win_safe_stem
            stem = _win_safe_stem(game_name)
            candidate = Path(rl_dir) / "Modules" / "PCLauncher" / system / f"{stem}.ini"
            if candidate.exists():
                pclauncher_ini = candidate
                console.print(f"  [dim]PCLauncher INI:[/dim] {pclauncher_ini}")
            else:
                console.print(
                    f"  [dim]PCLauncher INI:[/dim] {candidate} [dim](not found — skipped)[/dim]"
                )
        else:
            console.print(
                "  [yellow]--remove-pclauncher ignored:[/yellow] "
                "rocketlauncher_dir is not configured."
            )

    if apply_changes:
        db.remove_game(game_name)
        saved = _save_system_db(db, config, system, output_dir)
        console.print(f"  [green]Saved:[/green] {saved}")
        if pclauncher_ini is not None:
            try:
                kept = _generate_config_backup(pclauncher_ini, config)
                console.print(f"  [dim]↳ Backed up first: {escape(str(kept))}[/dim]")
                pclauncher_ini.unlink()
            except OSError as exc:
                err_console.print(f"  [red]Could not delete {escape(str(pclauncher_ini))}:[/red] {escape(str(exc))}")
                sys.exit(1)
            console.print(f"  [green]Deleted:[/green] {pclauncher_ini}")
    else:
        console.print("  [dim](dry run — pass --apply to write)[/dim]")
        if pclauncher_ini is not None:
            console.print(f"  [dim]would delete, after a backup:[/dim] {pclauncher_ini}")
    if not config.is_ignored(game_name, system):
        console.print(
            "  If the game's files are still there, the next update-db (GUI: New ROMs on Metadata & Media) or "
            "add-pc-system (GUI: Scan and add new games) puts it back on the wheel. To keep it off, run:"
        )
        end = "-- " if game_name.startswith("-") else ""
        console.print(f'  [cyan]spindoctor ignore add --system "{escape(system)}" {end}"{escape(game_name)}"[/cyan]'
                      "  (GUI: Maintenance > Ignored games)", soft_wrap=True)


def _game_move_impl(system, game_name, direction_or_pos, apply_changes, verbose, output_dir):
    """Shared logic for game move / move-up / move-down."""
    config = _checked_cfg()

    _print_dry_run(apply_changes)

    db = _wheel_to_edit(system, config)
    games = list(db.iter_xml_order())
    names = [g.name for g in games]
    total = len(names)

    if game_name not in names:
        console.print(f"[red]Game not found:[/red] {escape(game_name)} in {escape(system)}")
        raise SystemExit(1)

    idx = names.index(game_name)
    current_pos = idx + 1  # 1-based

    if direction_or_pos == "up":
        if idx == 0:
            console.print(f"[yellow]{escape(game_name)} is already at position 1.[/yellow]")
            return
        new_idx = idx - 1
    elif direction_or_pos == "down":
        if idx == total - 1:
            console.print(f"[yellow]{escape(game_name)} is already at position {total}.[/yellow]")
            return
        new_idx = idx + 1
    else:
        target = int(direction_or_pos)
        if not 1 <= target <= total:
            console.print(f"[red]Position {target} out of range (1–{total}).[/red]")
            raise SystemExit(1)
        new_idx = target - 1

    new_pos = new_idx + 1
    names.pop(idx)
    names.insert(new_idx, game_name)

    console.print(f"\n[blue bold]{system}[/blue bold]")
    console.print(f"  [dim]Database:[/dim] {db.xml_path}")

    if verbose:
        game = db.get(game_name)
        console.print(
            f"\n  [cyan]↕[/cyan] {escape(game_name)}\n"
            f"      [dim]Description:[/dim] {escape(game.description)}\n"
            f"      [dim]Year:[/dim] {escape(game.year)}  "
            f"[dim]Manufacturer:[/dim] {escape(game.manufacturer)}  "
            f"[dim]Genre:[/dim] {escape(game.genre)}\n"
            f"      Position: [yellow]{current_pos}[/yellow] → [green]{new_pos}[/green] of {total}"
        )
    else:
        console.print(f"  [cyan]↕[/cyan] {escape(game_name)}  #{current_pos} → #{new_pos}")

    if apply_changes:
        db.reorder_games(names)
        saved = _save_system_db(db, config, system, output_dir)
        console.print(f"  [green]Saved:[/green] {saved}")
    else:
        console.print("  [dim](dry run — pass --apply to write)[/dim]")


@game_group.command("move")
@_single_system_option("--system", "-s", required=True, help="System containing the game.")
@click.argument("game_name")
@click.argument("position", type=int)
@_game_move_options
def game_move_cmd(system, game_name, position, apply_changes, verbose, output_dir):
    """Move a game to a specific position in the wheel order.

    Position is 1-based (1 = first on the wheel).

    \b
    Examples:
      spindoctor game move --system "Nintendo 64" "Zelda" 1
      spindoctor game move --system MAME "1942" 5 --apply
    """
    _game_move_impl(system, game_name, str(position), apply_changes, verbose, output_dir)


@game_group.command("move-up")
@_single_system_option("--system", "-s", required=True, help="System containing the game.")
@click.argument("game_name")
@_game_move_options
def game_move_up_cmd(system, game_name, apply_changes, verbose, output_dir):
    """Move a game up one position in the wheel order.

    \b
    Examples:
      spindoctor game move-up --system MAME "1942"
      spindoctor game move-up --system MAME "1942" --apply
    """
    _game_move_impl(system, game_name, "up", apply_changes, verbose, output_dir)


@game_group.command("move-down")
@_single_system_option("--system", "-s", required=True, help="System containing the game.")
@click.argument("game_name")
@_game_move_options
def game_move_down_cmd(system, game_name, apply_changes, verbose, output_dir):
    """Move a game down one position in the wheel order.

    \b
    Examples:
      spindoctor game move-down --system MAME "1942"
      spindoctor game move-down --system MAME "1942" --apply
    """
    _game_move_impl(system, game_name, "down", apply_changes, verbose, output_dir)


@game_group.command("sort")
@_single_system_option("--system", "-s", required=True, help="System whose games to sort.")
@click.option("--by", "sort_by", default="description",
              type=click.Choice(["description", "name"], case_sensitive=False),
              show_default=True,
              help="Sort key: 'description' (display title, default) or 'name' (ROM filename).")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the sorted order. Without this flag, dry-run only.")
@click.option("--verbose", "-v", is_flag=True,
              help="Print the sorted game list before saving.")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
def game_sort_cmd(system, sort_by, apply_changes, verbose, output_dir):
    """Sort all games in a system's wheel database alphabetically.

    Leading articles (The, A, An) are ignored so "The Legend of Zelda"
    sorts under L, matching HyperSpin's own wheel sort convention.

    \b
    Examples:
      spindoctor game sort --system "Nintendo 64"
      spindoctor game sort --system MAME --apply
      spindoctor game sort --system MAME --by name --apply
    """
    config = _checked_cfg()

    _print_dry_run(apply_changes)

    db = _wheel_to_edit(system, config)
    games = list(db.iter_xml_order())
    if not games:
        console.print(f"[yellow]No games found in {system}.[/yellow]")
        return

    from .database import game_sort_key

    sorted_games = sorted(games, key=lambda g: game_sort_key(g.name, g.description, sort_by))
    sorted_names = [g.name for g in sorted_games]

    console.print(f"\n[blue bold]{system}[/blue bold]  ({len(sorted_games)} games)")
    console.print(f"  [dim]Database:[/dim] {db.xml_path}")
    console.print(f"  [dim]Sort by:[/dim] {sort_by}")

    if verbose:
        for i, g in enumerate(sorted_games, 1):
            console.print(f"  [cyan]{i:>4}[/cyan]  {escape(g.name)}"
                          + (f"  [dim]{escape(g.description)}[/dim]"
                             if g.description and g.description != g.name else ""))

    if apply_changes:
        db.reorder_games(sorted_names)
        saved = _save_system_db(db, config, system, output_dir)
        console.print(f"  [green]Saved:[/green] {saved}")
    else:
        console.print("  [dim](dry run — pass --apply to write)[/dim]")


@game_group.command("save-order")
@_single_system_option("--system", "-s", required=True, help="System whose game order to save.")
@click.option("--order-file", "order_file", required=True, type=click.Path(exists=True),
              help="Path to a UTF-8 text file with one ROM name per line, in the "
                   "desired order. Games not listed are appended after those that are.")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Commit the new order. Without this flag, dry-run only.")
@click.option("--output-dir", type=click.Path(), default=None,
              help="Write the edited DB into <output-dir>/Databases/<system>/ "
                   "instead of the live HyperSpin tree.")
def game_save_order_cmd(system, order_file, apply_changes, output_dir):
    """Save a custom game order to a system's wheel database.

    Reads an ordered list of ROM names from --order-file (one name per line)
    and writes that order to the system's XML database.  Games not listed in
    the file are appended after the listed entries so no entries are dropped.

    This is the CLI counterpart of the GUI's "Save Order" button in the
    Games tab, which writes a temp file and calls this command.

    \b
    Examples:
      spindoctor game save-order --system MAME --order-file order.txt
      spindoctor game save-order --system MAME --order-file order.txt --apply
    """
    config = _checked_cfg()

    _print_dry_run(apply_changes)

    names = Path(order_file).read_text(encoding="utf-8").splitlines()
    names = [n for n in names if n.strip()]

    db = _wheel_to_edit(system, config)
    before = {g.name: at for at, g in enumerate(db.iter_xml_order(), 1)}
    db.reorder_games(names)
    moved = [(before[g.name], at, g.name) for at, g in enumerate(db.iter_xml_order(), 1) if before[g.name] != at]
    console.print(f"\n[blue bold]{system}[/blue bold]")
    console.print(f"  [dim]Database:[/dim] {db.xml_path}")
    console.print(f"  [dim]Games in order file:[/dim] {len(names)}")
    console.print(f"  [dim]Games that change place:[/dim] {len(moved)}")
    for old, new, name in moved[:20]:
        console.print(f"    #{old} → #{new}  {escape(name)}")
    if len(moved) > 20:
        console.print(f"    [dim]… and {len(moved) - 20} more[/dim]")

    if apply_changes:
        saved = _save_system_db(db, config, system, output_dir)
        console.print(f"  [green]Saved:[/green] {saved}")
    else:
        console.print("  [dim](dry run — pass --apply to write)[/dim]")


# ─── tools-audit ──────────────────────────────────────────────────────────────

@cli.command("tools-audit")
@click.option("--extra-path", "extra_paths", multiple=True, type=click.Path(),
              help="Additional directory to scan for installed tools. "
                   "Repeatable.")
@click.option("--max-depth", type=int, default=4, show_default=True,
              help="How deep to descend into each scanned root.")
@click.option("--show-unknown", is_flag=True,
              help="List .exe files we found but don't recognize — useful "
                   "for telling us what to add to the registry.")
@click.option("--report", "report_csv", type=click.Path(dir_okay=False), default=None,
              help="Write a CSV report to this path.")
def tools_audit_cmd(extra_paths, max_depth, show_unknown, report_csv):
    """Audit third-party arcade tools installed on this PC.

    \b
    Read-only.  Scans HyperSpin\\Tools, RocketLauncher\\Modules, the
    emulators tree, Program Files and the Start Menu for known utilities
    (Tur-RemoveDupes, FatMatch, Sinden, DemulShooter, …) and reports
    whether spindoctor already covers each tool's job.

    Best run on the arcade cabinet itself.  Add --extra-path for any
    custom install locations the auto-scan misses.
    """
    from . import tools_audit as ta

    config = _cfg()
    roots = ta.default_scan_roots(config)
    extras = [Path(p) for p in extra_paths]
    result = ta.scan_for_tools(
        roots, extra_roots=extras, max_depth=max_depth,
        report_unknown=show_unknown,
    )

    console.print(Panel(" Tools audit ", style="bold blue"))

    if result.scanned_roots:
        console.print("[dim]Scanned:[/dim]")
        for r in result.scanned_roots:
            console.print(f"  [dim]·[/dim] {r}")
    if result.missing_roots:
        console.print("[dim]Skipped (not present):[/dim]")
        for r in result.missing_roots:
            console.print(f"  [dim]·[/dim] {r}")

    if not result.findings:
        console.print("\n[yellow]No known tools detected.[/yellow]")
        if not result.scanned_roots:
            console.print("[dim]Tip:[/dim] configure hyperspin_dir and "
                          "rocketlauncher_dir, or pass --extra-path.")
        return

    grouped = result.by_category()
    for category in ta.CATEGORY_ORDER:
        items = grouped.get(category)
        if not items:
            continue
        console.print(f"\n[bold]{ta.category_label(category)}[/bold]")
        tbl = Table(box=box.SIMPLE, show_header=True)
        tbl.add_column("Tool", style="yellow", no_wrap=False)
        tbl.add_column("Replaced by", style="cyan", no_wrap=False)
        tbl.add_column("Notes", style="dim", no_wrap=False)
        tbl.add_column("Path", style="dim", no_wrap=False)
        for finding in items:
            replaced = finding.entry.superseded_by or "—"
            paths = "\n".join(str(p) for p in (
                finding.matched_executables or finding.install_paths
            )[:3])
            tbl.add_row(finding.entry.name, replaced,
                        finding.entry.notes or "", paths)
        console.print(tbl)

    if show_unknown and result.unknown_executables:
        console.print(f"\n[bold]{ta.category_label(ta.CATEGORY_UNKNOWN)}[/bold]")
        console.print(f"[dim]({len(result.unknown_executables)} unrecognized "
                      "executables under scanned roots — first 50 shown)[/dim]")
        for u in result.unknown_executables[:50]:
            console.print(f"  · {u.path}")

    superseded = [f for cat in (ta.CATEGORY_ROM_TOOL,)
                  for f in grouped.get(cat, [])
                  if f.entry.superseded_by]
    if superseded:
        console.print(
            f"\n[green]→[/green] {len(superseded)} ROM/media tool(s) above "
            "are fully covered by spindoctor commands. Safe to uninstall "
            "once you've confirmed the spindoctor equivalent works for you."
        )

    if report_csv:
        _write_tools_audit_csv(result, Path(report_csv))
        console.print(f"\n[dim]Report saved:[/dim] {report_csv}")


# ─── lightgun ─────────────────────────────────────────────────────────────────

@cli.group("lightgun")
def lightgun_group():
    """Sinden / DemulShooter wiring for lightgun-enabled systems.

    \b
    `lightgun detect`    — find Sinden + DemulShooter, seed config from
                           systems already wired (RL INI DemulShooter hook,
                           or User Functions that start the gun software).
    `lightgun audit`     — show gun wiring status per system.
    `lightgun configure` — wire one system's RL INI (dry-run by default).
    """


def _print_unreadable_lightgun(unreadable: dict[str, OSError]) -> None:
    """Name the systems whose settings a detect or audit couldn't read."""
    for system, error in unreadable.items():
        err_console.print(f"[yellow]{escape(system)} wasn't checked: couldn't read its settings "
                          f"({escape(str(error))}).[/yellow]")


@lightgun_group.command("detect")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Persist detected lightgun systems into spindoctor config.")
@click.option("--verbose", is_flag=True, help="Print install paths and pre-wired system count.")
def lightgun_detect(apply_changes, verbose):
    """Detect installed lightgun gear and pre-wired systems."""
    from . import lightgun as lg

    config = _cfg()
    install = lg.detect_lightgun_install(config)

    grid = Table.grid(padding=(0, 2))
    grid.add_row("[cyan]Sinden software:[/cyan]",
                 str(install.sinden_software_dir) if install.has_sinden
                 else "[red]not found[/red]")
    grid.add_row("[cyan]DemulShooter:[/cyan]",
                 (escape(str(install.demulshooter_exe))
                  + (" [dim](demulshooter_path)[/dim]" if install.demulshooter_from_config else
                     " [dim](from RocketLauncher's settings)[/dim]"
                     if install.demulshooter_from_rocketlauncher else ""))
                 if install.has_demulshooter
                 else "[red]not found[/red]")
    grid.add_row("[cyan]Arcade Guns Utility:[/cyan]",
                 str(install.arcade_guns_dir) if install.arcade_guns_dir
                 else "[dim]not found[/dim]")
    console.print(grid)
    if not (install.has_sinden and install.has_demulshooter):
        console.print("\n[dim]Searched: the HyperSpin, RocketLauncher, and emulators folders, Program Files, "
                      "and your local programs, a few folders deep.[/dim]")
    if not install.has_demulshooter:
        console.print("If DemulShooter is in another folder, run [cyan]spindoctor config set "
                      "demulshooter_path <path to DemulShooter.exe>[/cyan].")
    if (len(install.demulshooter_candidates) > 1
            and not (install.demulshooter_from_config or install.demulshooter_from_rocketlauncher)):
        console.print(f"\n[yellow]DemulShooter is in {len(install.demulshooter_candidates)} "
                      "folders[/yellow] — the first is used. Pick the one "
                      "your cabinet runs with [cyan]spindoctor config set "
                      "demulshooter_path <path>[/cyan]:")
        for exe in install.demulshooter_candidates:
            console.print(f"  · {escape(str(exe))}")

    unreadable: dict[str, OSError] = {}
    wiring = lg.detect_lightgun_wiring(config, unreadable)
    pre_wired = list(wiring)
    already_marked = set(config.lightgun_systems())
    new_systems = [s for s in pre_wired if s not in already_marked]

    if pre_wired:
        console.print(f"\n[bold]Systems already wired for light guns[/bold] "
                      f"({len(pre_wired)}):")
        for s in pre_wired:
            mark = " [dim](already in config)[/dim]" if s in already_marked else ""
            console.print(f"  · {escape(s)} [dim]({escape(wiring[s])})[/dim]{mark}")
    else:
        console.print("\n[dim]No systems found with DemulShooter Pre_Launch_App "
                      "or User Functions gun wiring.[/dim]")
    _print_unreadable_lightgun(unreadable)
    if unreadable and apply_changes:
        _mark_failed()

    if new_systems and not apply_changes:
        console.print(f"\n[yellow]DRY RUN[/yellow] — would mark "
                      f"{len(new_systems)} system(s) as lightgun in config: "
                      f"{', '.join(new_systems)}")
        console.print("[dim]Re-run with --apply to persist.[/dim]")
    elif new_systems and apply_changes:
        for s in new_systems:
            config.set_lightgun(s, True)
        save_config(config)
        console.print(f"\n[green]✓[/green] Marked {len(new_systems)} "
                      f"system(s) as lightgun in spindoctor config.")
    if verbose:
        console.print(
            f"[dim][verbose] sinden={install.sinden_software_dir or 'not found'}, "
            f"demulshooter={install.demulshooter_exe or 'not found'}, "
            f"pre-wired={len(pre_wired)}, new={len(new_systems)}[/dim]"
        )


@lightgun_group.command("audit")
def lightgun_audit():
    """Show gun wiring (INI hooks, User Functions) for every lightgun system in config."""
    from . import lightgun as lg

    config = _cfg()
    systems = config.lightgun_systems()
    if not systems:
        console.print("[yellow]No lightgun systems configured.[/yellow] "
                      "Run [cyan]spindoctor lightgun detect --apply[/cyan] "
                      "or set [cyan]system_overrides[].lightgun = true[/cyan].")
        return

    install = lg.detect_lightgun_install(config)
    if not install.has_demulshooter:
        console.print("[red]DemulShooter wasn't found.[/red] "
                      "Audit will still report INI status, but configure "
                      "will fail until it is installed, or [cyan]spindoctor config set "
                      "demulshooter_path <path to DemulShooter.exe>[/cyan] says where it is.")

    tbl = Table(box=box.ROUNDED)
    tbl.add_column("System", style="cyan")
    tbl.add_column("INI", style="dim")
    tbl.add_column("Pre_Launch_App")
    tbl.add_column("Target")
    tbl.add_column("Post_Launch_App")
    tbl.add_column("User Functions")
    user_functions = (lg.index_user_functions(Path(config.rocketlauncher_dir))
                      if config.rocketlauncher_dir else None)
    unreadable: dict[str, OSError] = {}
    for s in systems:
        switch = None
        try:
            status = lg.audit_system_wiring(s, config, user_functions=user_functions)
            if status and not (status.is_wired or status.wired_via_user_functions):
                switch = lg.demulshooter_switch(Path(config.rocketlauncher_dir), s)
        except OSError as e:
            unreadable[s] = e
            tbl.add_row(s, "[red]can't read[/red]", "—", "—", "—", "—")
            continue
        if not status:
            tbl.add_row(s, "[red]missing[/red]", "—", "—", "—", "—")
            continue
        # No hooks are needed when User Functions cover every launch choice, when
        # RocketLauncher starts DemulShooter itself, or when nothing needs it.
        no_hooks = ("none" if status.user_functions_system_wide else
                    "RocketLauncher's own switch" + ("" if switch[0] else ", some games") if switch else
                    "not needed" if lg.no_demulshooter_reason(s) else "")
        pre = ("[green]wired[/green]" if status.pre_launch
               else f"[dim]{no_hooks}[/dim]" if no_hooks else "[red]none[/red]")
        post = ("[green]wired[/green]" if status.post_launch
                else f"[dim]{no_hooks}[/dim]" if no_hooks and not status.is_wired else "[yellow]none[/yellow]")
        uf_label = ("[green]wired[/green]" if status.user_functions_system_wide
                    else "[yellow]partial[/yellow]")
        uf = (f"{uf_label} ({escape(status.user_functions_where())})"
              if status.wired_via_user_functions else "—")
        tbl.add_row(
            s, status.ini_path.name, pre, status.target or "—", post, uf,
        )
    console.print(tbl)
    _print_unreadable_lightgun(unreadable)


@lightgun_group.command("configure")
@_single_system_option("--system", "-s", required=True,
              help="HyperSpin system name to wire up.")
@click.option("--target", default=None,
              help="DemulShooter -target value. Auto-detected for known systems.")
@click.option("--extra-args", default=None,
              help="Arguments to add to the default ones "
                   "(demulshooter_extra_args in the settings, or '-noresize').")
@click.option("--apply", "apply_changes", is_flag=True,
              help="Write the INI changes. Without this flag, dry-run only.")
@click.option("--verbose", is_flag=True, help="Print the INI path and Pre/Post launch commands written.")
def lightgun_configure(system, target, extra_args, apply_changes, verbose):
    """Wire DemulShooter pre/post-launch hooks into a system's RL INI."""
    from rich.text import Text

    from . import lightgun as lg

    config = _cfg()
    # detect_lightgun_install applies the demulshooter_path override.
    install = lg.detect_lightgun_install(config)

    args = lg.with_extra_args(
        config.demulshooter_extra_args or lg.DEFAULT_DEMULSHOOTER_ARGS, extra_args)
    try:
        plan = lg.plan_wire_system(
            system, config, install,
            target_override=target, extra_args=args,
        )
    except lg.NoDemulShooterTarget as e:
        # Nothing is wrong: the emulator reads the guns without DemulShooter.
        console.print(f"[yellow]{escape(str(e))}[/yellow]")
        console.print("Nothing to wire: no INI changed. Pass --target to "
                      "start DemulShooter for this system anyway.")
        return
    except ValueError as e:
        err_console.print(f"[red]{escape(str(e))}[/red]")
        sys.exit(1)

    console.print(Panel(f" Lightgun configure: {system} ", style="bold blue"))
    grid = Table.grid(padding=(0, 2))
    grid.add_row("[cyan]Target:[/cyan]", plan.target)
    grid.add_row("[cyan]INI path:[/cyan]", str(plan.ini_path))
    grid.add_row("[cyan]Pre_Launch_App:[/cyan]", plan.pre_launch_command)
    grid.add_row("[cyan]Post_Launch_App:[/cyan]", plan.post_launch_command)
    console.print(grid)
    for note in plan.notes:
        console.print("  [yellow]·[/yellow]", Text(note))  # quotes a command: no markup
    for warning in plan.warnings:
        console.print(f"\n[bold yellow]Warning:[/bold yellow] {escape(warning)}")

    back_up = plan.changes_ini and config.backup_before_modify
    if not apply_changes:
        if back_up:
            console.print("  [dim]The INI is backed up first.[/dim]")
        console.print("\n[yellow]DRY RUN[/yellow] — re-run with --apply "
                      "to write the INI.")
        return

    backup = _generate_config_backup(plan.ini_path, config) if back_up else None
    written = lg.apply_wire_plan(plan, config)
    config.set_lightgun(system, True)
    save_config(config)
    console.print(("\n[green]✓[/green] Wrote DemulShooter hooks to " if plan.changes_ini else
                   "\n[green]✓[/green] The DemulShooter hooks were already in ")
                  + f"[cyan]{written}[/cyan] and marked '{system}' as a "
                  "lightgun system in spindoctor config.")
    if backup:
        console.print(f"[dim]Backup: {escape(str(backup))}[/dim]")
    if verbose:
        console.print(f"[dim][verbose] INI: {plan.ini_path}[/dim]")
        console.print(f"[dim][verbose] Pre_Launch_App={plan.pre_launch_command}[/dim]")
        console.print(f"[dim][verbose] Post_Launch_App={plan.post_launch_command}[/dim]")


# ─── find-global ──────────────────────────────────────────────────────────────

@cli.command("find-global")
@click.argument("query")
@click.option("--limit", type=int, default=50, show_default=True,
              help="Max results per system.")
@click.option("--exact", is_flag=True,
              help="Match only when the query equals the title (case-insensitive).")
def find_global(query: str, limit: int, exact: bool):
    """Search every configured system's HyperSpin database for *query*.

    Replaces Hypersearch — type a title, get every system that has it.
    """
    config = _checked_cfg()
    systems = get_systems(config)
    if not systems:
        err_console.print("[red]No systems configured.[/red]")
        sys.exit(1)

    q = query.lower()
    limit = max(limit, 1)
    tbl = Table(box=box.ROUNDED, title=f"Matches for '{escape(query)}'")
    tbl.add_column("System", style="cyan")
    tbl.add_column("Title", style="yellow")
    tbl.add_column("Description", style="dim")

    total = 0
    cut: list[str] = []
    skipped: list[tuple[str, str]] = []
    for sys_name in systems:
        try:
            db = load_database(sys_name, config.databases_dir)
        except Exception as exc:  # noqa: BLE001 — report, don't suppress
            # The original code silently skipped systems whose XML
            # failed to parse — users wondered why "Mario" matched on
            # NES but not SNES with an obvious typo in the file. Keep
            # the loop going so other systems still match, but
            # surface what was skipped at the bottom.
            skipped.append((sys_name, f"{type(exc).__name__}: {exc}"))
            continue
        if exact:
            matches = [
                (name, entry) for name, entry in db.games().items()
                if q == name.lower() or q == entry.description.lower()
            ]
        else:
            matches = [
                (name, entry) for name, entry in db.games().items()
                if q in f"{name} {entry.description}".lower()
            ]
        for name, entry in sorted(matches, key=lambda item: item[0])[:limit]:
            tbl.add_row(escape(sys_name), escape(name), escape(entry.description or ""))
        total += len(matches)
        if len(matches) > limit:
            cut.append(f"{escape(sys_name)} ({len(matches)})")

    if total == 0:
        console.print(f"[yellow]No matches for '{escape(query)}'.[/yellow]")
    else:
        console.print(tbl)
        console.print(f"[dim]{total} match(es) across {len(systems)} system(s).[/dim]")
    if cut:
        console.print(f"[yellow]Only the first {limit} are listed for {', '.join(cut)}.[/yellow] "
                      "Type more of the title, or raise --limit.")
    if skipped:
        console.print(
            f"[red]Skipped {len(skipped)} database(s) due to load errors:[/red]"
        )
        for sys_name, reason in skipped:
            console.print(f"  [dim]{escape(sys_name)}:[/dim] [yellow]{escape(reason)}[/yellow]")


if __name__ == "__main__":
    # `python -m spindoctor.cli` is the documented fallback when the console
    # scripts aren't on PATH (docs/installation.md, docs/troubleshooting.md).
    cli()
