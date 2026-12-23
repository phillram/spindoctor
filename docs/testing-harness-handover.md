# GUI ⇄ CLI test harness: handover

Status as of 2026-12-22, branch `test/cabinet-harness` (from `origin/main` at v3.12.0), last commit pushed.

## Resume here

* Bugs 1, 2, 3 and 7 below are fixed (commits `2fd9638a`, `127276f0`, `41be4fd1`, `83a2df51`). The baseline
  has **zero crashes** and `KNOWN_CRASHES` is empty; the contract test also fails on unhandled worker-thread
  exceptions now.
* Next: bug 4. `Games / Add new PC games / Scan and add new games` (`_run_pc_rename`, `gui.py` ~11737) sends
  `add-pc-system <system>` for whatever `_systems_old_var` holds, which the global system picker sets to an
  arcade/console wheel (baseline: `add-pc-system "Nintendo Entertainment System" ...`, exit 0, so it is
  pinned as passing). Fix: only offer/accept systems whose RocketLauncher default emulator is PCLauncher
  (check how the PC dropdown is filled), flash a validation otherwise, and add a test; then regenerate the
  baseline. Ideally the CLI `add-pc-system` itself refuses a non-PC existing wheel too.
* Then bugs 5 and 6, then the "Next steps" list.
* Check each fix with: `python -m tests.harness.baseline --write`, review `git diff tests/gui_baseline.json`,
  then `python -m pytest -q tests/test_gui_cli_contract.py tests/test_cli_gui_sync.py` (about 1 min each).

## Goal

The owner's cabinet (Windows 10, offline) is the baseline: every feature must work there. The GUI is the main
product and must do all its work by running CLI commands: no logic of its own beside the CLI, no CLI command
without a GUI path. Tests must prove this automatically on every PR instead of finding bugs on the cabinet.

## What exists (this branch)

| File | What it does |
| --- | --- |
| `tests/harness/cabinet.py` | Builds a synthetic cabinet: HyperSpin, RocketLauncher, LEDBlinky, ROMs (real zips, cue/bin, m3u), PNGs, paths with spaces. `write_config()` points config at it. |
| `tests/harness/gui_driver.py` | Builds the real GUI (all 16 pages), presses every button, records the CLI commands sent to `_run_cli`, validation prompts, errors, dialogs, windows (with buttons cut off), exceptions. Native Tk dialogs (colour picker, file/save/folder, message boxes) are replaced at the Tcl level so nothing waits for a person. |
| `tests/harness/cli_runner.py` | Runs each command as a real subprocess in its own copy of the cabinet and HOME. A `sitecustomize` blocks the network, `os.startfile` and every program except Python/ffmpeg; PATH holds only Python and System32. |
| `tests/harness/baseline.py` | `collect()` presses everything (Apply off, then on), runs every command and all 316 Console presets, and normalises paths. `python -m tests.harness.baseline --write` regenerates `tests/gui_baseline.json`. Takes about 50 s. |
| `tests/gui_baseline.json` | Pinned result: per button and Apply state, the exact command lines sent and each one's exit code; per preset, its exit code. |
| `tests/harness/known_bugs.py` | Crashes found and not yet fixed. Can only shrink. |
| `tests/test_gui_cli_contract.py` | Fails on new crashes, fixed-but-listed crashes, button exceptions, cut-off dialog buttons, and (on Windows) any difference from the baseline, naming the button and showing the command's output. |
| `tests/test_cli_gui_sync.py` | Every CLI command has a GUI button (`GUI_GAPS` lists 72 today); GUI runs only `spindoctor`, not `spindoctor-fav/-recent/-stats` (`STANDALONE_GAPS`); `gui.py` imports no backend work (`IMPORT_GAPS`). All lists can only shrink. |

The original baseline was identical over three consecutive collections. The initial contract/sync tests passed
(6 tests). The full suite passed apart from
`tests/test_gui.py::test_sidebar_scrolls_to_keyboard_focus_at_different_scales[2.0]`, which already fails on
`origin/main`.

### Launch-failure fixes

MAME launch failures now become the existing warning instead of escaping as `OSError`; Task Scheduler launch
failures become the existing user-facing `RuntimeError`. Both GUI auto-run status labels show an unknown status
with the error when the scheduler cannot be queried. Added missing/blocked/invalid executable regression tests.
Targeted validation: 562 passed, 3 skipped (the known sidebar scale tests excluded).
Regenerated baseline: 286 buttons, 316 presets, 4 remaining CLI crashes, all folder-as-file failures.
The LEDBlinky audit report-path failure was previously hidden by its MAME launch failure.

### Worker-thread fixes

Main Menu save and curate preview now hand results back through `_run_background` (queue polled on the Tk
thread) instead of calling `root.after` from a worker. The curate preview keeps its status variable alive and
ignores results once its window is closed. `tests/test_gui_cli_contract.py` now turns any unhandled
worker-thread exception into a failure. New tests run the work on a real thread and cover success, locked file,
invalid data, failed scan and closing the window early.

### Report destination fixes

Audit, LEDBlinky audit, theme scan and all report formats reject directory destinations during argument
validation. Shared report writing creates missing parent folders and converts open/write/close failures to
actionable CLI errors (permission denied, full disk, etc.). Added 24 regression cases covering these paths.
Targeted report/smoke/theme validation: 83 passed; Ruff passed.
Regenerated baseline: 286 buttons, 316 presets, **zero CLI crashes**. `KNOWN_CRASHES` is now empty.

### Intro Video selection fixes

The list keeps an identity map for real videos, cleared on every refresh. Remove selects only enabled videos;
Restore selects only disabled videos. Empty/error placeholder rows never become CLI arguments.
Thirteen new real-Treeview regression tests cover placeholders, errors, empty and mixed selection, Apply
off/on, completion refresh and stale identities. All passed. The cabinet fixture now includes a disabled
intro and the driver selects videos of the right state for each action, so Restore remains exercised
rather than weakening `GUI_GAPS`. Baseline regenerated with zero CLI crashes.

Not wired into CI yet (see step 1 below).

## Bugs found so far (to fix)

1. **Fixed:** a program that can't start no longer crashes the command with a traceback.
2. **Fixed:** report commands reject folders where a file is expected and handle report write failures.
3. **Fixed:** Intro Video Remove/Restore ignores placeholder rows and wrong-state videos.
4. Games **Scan and add new games** offers `add-pc-system` for an arcade (non-PC) system.
5. `cleanup run` Console preset is a usage error (exit 2); several other presets fail (see `presets` with exit 2 in
   the baseline).
6. `migrate --target <folder inside the cabinet>` succeeds, copying the cabinet into itself.
7. **Fixed:** Main Menu save and curate preview no longer call Tk from worker threads.

## GUI work that bypasses the CLI (from a code audit)

Writes done in-process instead of through a CLI command: first-run wizard and Setup **Save** (`config set`),
theme **Apply** (`theme-apply --apply`), Main Menu **Save order** (`mainmenu set-order` + hide/show; needs a bulk
form), curate preview apply (`curate --apply` with a selection file), ignore viewer remove (`ignore remove`),
test **Stop** request file (no CLI yet), wheel auto-refresh `.bat`/`.vbs`/logon task install, repair and remove
(no CLI yet).

Reads that recompute what a CLI command already reports (should use the GUI's existing `_cli_json` helper with a
`--json` option): systems list, Main Menu table, game lists/genres, exe candidates, doctor in the wizard, theme
scan/plan, overrides, curate preview, wheel-start overview, colour list, test results, fonts, media batches, idle
tour settings, boot intros, intro video list.

## Owner decisions

* Cabinet helpers (`toolkit shutdown/restart/...`, idle tour, watchdog) count as covered: the GUI installs them
  with `install-tools` and the cabinet runs them.
* Remove the interactive `config init` and `mainmenu edit` commands; the Setup and Systems pages replace them.
* The cabinet is offline and never used for development. Cabinet testing uses a snapshot carried by USB.
* How strict the gates are is decided after seeing the first results.

## Next steps, in order

1. **CI**: the tests already run in `ci.yml`'s pytest jobs (Windows runs the exact baseline compare). Check that
   the Windows job's time stays acceptable; mark the contract test `-n` friendly if needed.
2. **Driver fills fields** so buttons stopped by validation (68 presses) reach their command: per-button setup
   hooks (system, game, new name, ticked helpers). This closes most of `GUI_GAPS`.
3. **Fake programs in the sandbox**: route `mame.exe -listxml` to canned output, a stateful fake `schtasks.exe`,
   and give the cabinet full LEDBlinky files (`Colors.ini`, `Color-RGB.ini`, `controls.ini`,
   `LEDBlinkyControls.xml`, a full input map), a real `backup create` backup, a scrub backup, a migration manifest
   and DemulShooter, so commands exercise real paths instead of "file not found".
4. **Fix the bugs above**, removing each from `known_bugs.py` / regenerating the baseline.
5. **Move GUI writes and duplicated reads onto the CLI** (lists above), shrinking `IMPORT_GAPS`; switch the GUI
   and the Refresh helpers from `spindoctor-fav/-recent/-stats` to `spindoctor fav/recent/stats-report`.
6. **Add GUI paths** for the remaining `GUI_GAPS`; remove `config init` and `mainmenu edit`.
7. **Write-and-undo checks**: for every `--apply` command with an undo, run apply then undo on a copy and require
   the cabinet byte-identical afterwards.
8. **Layout matrix**: run the driver at 1280x720 and 1920x1080, scale 1.0 and 1.5, and require no cut-off buttons
   on pages as well as dialogs.
9. **Cabinet snapshot**: `spindoctor snapshot` (run on the cabinet from USB) copies settings/databases/configs and
   records large files by size plus head/tail bytes; a local "shadow cabinet" rebuilds them as sparse files. Run
   the same harness against it on this PC (self-hosted runner or locally), with its own baseline kept outside the
   public repo.
10. **On-cabinet acceptance**: `spindoctor selftest` on the stick (read-only checks, sample launches, HyperSpin and
    LEDBlinky checks) writes a signed results file; the release workflow refuses to publish without a passing one
    for that build.

Scratch scripts used during exploration (not committed): `build/explore_gui.py`, `build/check_determinism.py`
(collects N times and prints any difference from the baseline).
