# Files and storage

User state lives in `%USERPROFILE%\.spindoctor\` on Windows, `~/.spindoctor/`
elsewhere. In the GUI, **History → More → Open SpinDoctor's folder** opens it, and
**Undo** on that page uses the recovery records below. The EXE's folder is not the
configuration directory.

## Settings, logs and caches

| Path under `.spindoctor` | Contents / retention |
|---|---|
| `config.json` | Paths, scraper credentials, overrides and GUI preferences; keep private |
| `config.corrupt-*.json` | Rescue copies of invalid configuration; can contain old secrets |
| `favorites.json` | Cross-system favorites, and which of them HyperSpin marked; deleting loses the saved list. One that can't be read is never saved over, and no wheel is built without it |
| `favorites.corrupt-*.json` | Rescue copies of a `favorites.json` that couldn't be read |
| `scraper.log[.1/.2]` | Provider diagnostics, 512 KB rotation with two backups |
| `history/` | The last 200 commands run in the GUI, one file each: the command, when it ran, how it ended, and its output with passwords and keys as `***`. Of an output over 32,000 characters only the start and the end are kept, so the folder stays under about 7 MB. Never in backups; **History → More → Clear history…** empties it |
| `toolkit.log[.1]` | Cabinet actions, idle tour and HyperSpin watchdog, 256 KB rotation with one backup |
| `metadata_cache/` | Provider responses without your ScreenScraper account (taken out of older files at the next fetch), default TTL 30 days; safe to rebuild |
| `match_cache/` | Saved match decisions; deleting re-prompts, does not undo XML edits. `doctor --apply` removes those of games that are neither on the wheel nor in its ROM folders, and keeps a wheel's whole list when either can't be read |
| `media_pick_cache/`, `pc_titles_cache/` | Media/title choices; deleting re-prompts |
| `mame_listxml_cache/` | Shared per-MAME controls dump, read from MAME again once its program changes; safe to regenerate |
| `ledblinky_library/` | Preserved custom/pruned controls and colors, **not disposable cache** |
| `spindoctor-path.txt` | Where SpinDoctor was last opened from, for cabinet helpers whose EXE was moved; updated at each start, never in backups |
| `gui.lock` | OS-backed single-instance lock; remaining file after a crash is harmless |

Metadata-cache filenames hash the full source/system/game identity to avoid
sanitized-name collisions. Listxml caches refresh when the MAME binary is newer.
Use `cleanup categories`, `cleanup audit`, then a narrowly scoped cleanup plan.
Do not bulk-delete `.spindoctor` to clear a cache.

## Recovery records

| Directory | Owner |
|---|---|
| `backups/` | Wheels that `fav clear`, `recent clear` and `stats-report clear-wheel` removed, while `backup_dir` isn't set: one `scrub-<timestamp>` folder per run, for `scrub-restore` |
| `curation/` | Archived region/revision variants |
| `edits/` | Batch metadata edits |
| `renames/` | Rename/clone |
| `migrations/` | Drive migration |
| `media_imports/` | Local media import, and generated media that was put in. A `.kept` folder holds files an undo set aside: delete it once you miss nothing in it |
| `play-times/` | Files `play-times --apply` changed, as they were: one folder per run, with the `undo.json` that `play-times --undo` reads |
| `rocketlauncher-settings/` | Good copy of `RocketLauncher.ini`, and files `rl-settings --restore` replaced |
| `themes/` | Theme-swap manifests and overwritten-file backups. A `manifest.kept` folder holds copies of the originals of files an undo left alone because you changed them: delete it once you miss nothing in it |
| `tests/` | Launch-test and recording runs, and the active recovery journal |

Misplaced-file manifests live at the ROM root; restructure manifests live in
the system ROM folder. Snapshot manifests live inside the backup destination.
`spindoctor undo` lists them all, apart from `backups/`, `rocketlauncher-settings/`, and
`tests/`. **History → Can be undone** shows the same list.
Keep incomplete manifests until recovery is resolved.
[Undo commands](workflows.md#recovery-from-mistakes).

### Launch-test runs

`tests/<run>/` holds `report.html`, `results.csv/json`, the plan, logs,
screenshots, statistics backup, cleanup report/baseline and recovery journal.
`test_results_dir` overrides the root. Do not delete `active.json` to bypass an
unfinished run: use `spindoctor test --recover`. Delete it only when that says
the run can't be finished. `stats-before-recovery/` holds the play statistics as
they were before a recovery changed them; `scrub-restore` can put them back.
`results-damaged.csv` is a results file a power cut damaged, from before a resume. Remove old runs only after
recovery and retention needs are settled. Screenshots may show the whole monitor.

### Generated media

`generated-media/<batch>/` (under `output_dir` when set, else here) holds what
`generate-media` made: `stage.json`, `review.html` and the files as they would
lie in `Media`. Safe to delete once put in. In HyperSpin's media folders,
`spindoctor-placeholders*.json` names the files that only stand in for missing
media; without it they count as real media. [Guide](generate-media.md).

## Configured destinations

### `output_dir`

Used by supporting commands, and the folder the GUI offers when you save a run or
a check, not by every writer. Check each
command's `--output`/`--output-dir` behavior before treating it as staging.

### `backup_dir`

Default snapshot root and supported automatic backup mirror. Some writers leave
timestamped `.bak` files beside originals instead. `backup sidecar list` finds
them in both places, and `backup sidecar restore` puts one back. A sidecar is not a full snapshot.
A copy named `MAME.<date>.bak` can be of `MAME.xml` or `MAME.ini`; `backup sidecar`
looks inside to tell which. A snapshot's `Settings` folder holds your scraper
passwords and keys; its `manifest.json` doesn't, unless an older version made it.
Keep the oldest `controls.ini.*.bak` beside LEDBlinky's `Controls.ini` when
clearing old ones: `ledblinky profiles` reads LEDBlinky's community controls
data from it ([LEDBlinky](cabinet-architecture-reference.md#ledblinky)).

### `atomic_tmp_dir`

Optional scratch folder for supporting atomic writers. It must share the target
filesystem; otherwise they fall back beside the destination. Per-file replacement
is not a multi-file transaction or a power-loss durability guarantee.
Safe cleanup selects only identifiable `spindoctor-atomic-*.tmp` leftovers;
generic `.tmp` files, including older unmarked leftovers, are preserved.
Do not run cleanup while another SpinDoctor command is writing files.

### `auto_audit_export_dir`

Optional automatic post-write audit exports where supported; reports contain
library names and paths.

## Cabinet files

SpinDoctor reads/writes HyperSpin `Databases`, `Media` and selected `Settings`;
RocketLauncher settings, PCLauncher INIs and helper scripts; LEDBlinky
controls/colors/settings; ROMs selected for rename, movement or curation.
It keeps three files of its own beside what they describe:
`spindoctor-brightness.json` in the LEDBlinky folder (your colors before they
were dimmed), `spindoctor-copies.json` beside the automatic copies of LEDBlinky's
files (what each was made before), and `spindoctor-batch.json` in a folder of
animations it made.

Intro pool files live in `intro_randomizer_dir` (retired files in `Disabled`);
swap replaces `intro_video_target`. Generated autorun scripts and Task Scheduler
entries reference your SpinDoctor installation. One-file runtime extraction is
temporary, not library storage.

See [cabinet formats](cabinet-architecture-reference.md) and
[privacy before sharing files](privacy.md).
