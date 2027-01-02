# Configuration

Settings live in `%USERPROFILE%\.spindoctor\config.json`
(`~/.spindoctor/config.json` on macOS/Linux). Save through **GUI → Setup** or:

```text
spindoctor config init
spindoctor config show
spindoctor config set default_metadata_source auto
spindoctor config set region_preferences "USA,World,Europe,Japan"
```

Settings save immediately, without `--apply`. `config init` offers the current
values on re-run. `config set` handles scalar/list values; use dedicated commands for
mappings. `config set --help` says what each setting does, and so does **Setup → All
other settings**, which changes them too. `config show --json` has the same list, with
each value and its default, for scripts. A yes/no setting takes `on`, `off`, `true`, `false`, `yes`, `no`, `1`, or
`0`, and refuses anything else. `config show` hides passwords and keys but shows
your user names and folders, so review it before sharing.

Type a folder or file as a full path, such as `D:\Games`: part of one is refused,
as it would depend on where SpinDoctor is started. `mame_executable` and
`ffmpeg_path` can also be just a name, such as `mame.exe`, of a program on PATH.
Quotes around a path, which Windows' **Copy as path** adds, are left out.

Four folders are required: `roms_dir`, `hyperspin_dir`, `emulators_dir`, and
`rocketlauncher_dir`. Setup, `config init`, and `config set` save a path that looks
wrong, as its drive may not be connected, and name what to check: a missing folder,
a file where a folder belongs (or the other way round), or a HyperSpin folder
without `Databases`. `spindoctor doctor` fails on the same problems.

A setting SpinDoctor doesn't know, added by hand or by another version, stays in
`config.json` when it saves.

If a hand edit leaves `config.json` unreadable, `spindoctor doctor` says which line
and column is wrong, and the GUI says so when it opens. Until you fix or delete the
file, SpinDoctor runs with default settings and saves none, so nothing in it is
lost. It also keeps a copy beside it, `config.corrupt-<date>.json`.

## Paths

| Key | Purpose |
|---|---|
| `roms_dir` | ROM root, normally one folder per system |
| `hyperspin_dir` | Folder containing Databases, Media and Settings |
| `rocketlauncher_dir`, `emulators_dir` | Launcher and emulator roots |
| `ledblinky_dir` | LEDBlinky installation |
| `mame_executable` | MAME used for cached `-listxml` controls data |
| `output_dir` | Output for supporting commands, and where the GUI offers to save a file; not universal staging |
| `backup_dir` | Default snapshot/backup root; supported writers mirror sidecars here |
| `atomic_tmp_dir` | Optional temp folder; must share the destination filesystem or writers fall back beside the destination |
| `auto_audit_export_dir` | Automatic post-write audit CSV destination where supported |
| `intro_randomizer_dir`, `intro_video_target` | Intro pool and the actual boot-video file to replace |
| `ffmpeg_path` | Explicit ffmpeg binary; otherwise auto-detected |
| `demulshooter_path`, `demulshooter_extra_args` | Where DemulShooter is, and its default arguments (`-noresize` when empty) |

Choose a MAME build whose controls database fits your library; this does not
change which MAME RocketLauncher launches. Newer builds can have different
machine coverage. Listxml is cached per executable and invalidated by mtime.

Install compatible ffmpeg/ffprobe to inspect media and repair unsupported MP4
audio. Automatic repair copies video and re-encodes audio to AAC when needed;
`check-videos --all --apply` repairs videos already in HyperSpin's media, and
re-encodes the ones whose picture isn't H.264
([videos that don't play or have no sound](troubleshooting.md#media-and-wheels)).
[`generate-media`](generate-media.md) also records games and makes clips with them.

## Scraping and library policy

| Key | Default / meaning |
|---|---|
| `screenscraper_user`, `screenscraper_pass` | Optional ScreenScraper account |
| `screenscraper_devid`, `screenscraper_devpassword` | App credentials; override only with an issued developer pair (ScreenScraper issues them on request through its forum; it refuses the bundled `SpinDoctor` value) |
| `thegamesdb_key` | Optional TheGamesDB API key |
| `default_metadata_source` | `auto`: ScreenScraper and TheGamesDB, or the one you have a login for. The app's Source boxes start at this choice. Or select `screenscraper`, `thegamesdb`, `launchbox`, `libretro`, `both`, or a comma list asked in order (`launchbox,thegamesdb`); see [media sources](media-sources.md) |
| `max_concurrent_downloads` | `4` |
| `match_threshold`, `interactive_matching` | `0.80`, `true` |
| `metadata_cache_enabled`, `metadata_cache_ttl_days` | `true`, `30` |
| `backup_before_modify` | `true`, for writers honoring this setting; not a universal undo guarantee |
| `region_preferences` | USA, World, Europe, Japan |
| `strip_variant_tags_in_display_name` | `false` |

Set an explicit source again afterward if needed. Credentials are saved locally,
not encrypted; [protect settings and backups](privacy.md).

## Per-system overrides

```text
spindoctor config system set "MAME (Vector)" --rom-path J:\Games\MAME --emulator MAME
spindoctor config system list
spindoctor config system clear "MAME (Vector)"
```

Optional flags set only supplied values: `--screenscraper-id`, `--thegamesdb-id`,
`--rom-extensions` (`zip,7z`; `*.zip; *.7z` works too), `--layout` (`flat`, `per-game-folder`, `multi-disc-m3u`),
`--emulator`, `--rom-path`, `--launchbox-platform` and `--libretro-system` (both
repeatable, searched in order). An empty value (`--emulator ""`) removes that
override and leaves the others. In the GUI, these are under **Settings** on Systems.
Emulator names must match RocketLauncher's registry.
Existing launcher choices are not universally overwritten by config generation.

`lightgun configure --apply` also tracks a system as lightgun-enabled.
Turning its tracking flag off does not remove launch hooks.

## Per-game overrides

```text
spindoctor config game-override set "PC Games" Hades --steam-app-id 1145360
spindoctor config game-override list
spindoctor config game-override clear "PC Games" Hades
```

`--screenscraper-id`, `--thegamesdb-id` and `--steam-app-id` accept IDs or supported
provider URLs. Exact system/game names matter. Scraper IDs bypass name matching;
if an explicit ID fails, no other game is chosen silently. An empty value
(`--thegamesdb-id ""`) removes that ID and leaves the others.

Use `ignore` for exclusions (`curate` leaves ignored games alone too; capitals
don't matter), `match` for cached match decisions, and
`emulator-title` for synthetic-launch window-title mappings (in the GUI, **Window title
of** under **Settings** on Systems).

## Launch-test settings

| Keys | Defaults / meaning |
|---|---|
| `test_skip_systems` | Empty list; explicit `--system` can include skipped wheels |
| `test_skip_pclauncher`, `test_skip_custom_wheels` | `true`, `true` |
| `test_per_system`, `test_game_seconds` | `3`, `20` |
| `test_launch_timeout`, `test_close_timeout`, `test_cooldown` | `90`, `25`, `3` seconds |
| `test_helper_processes` | Additional helper EXEs; `!name.exe` removes a built-in exclusion |
| `test_ignore_log_errors` | `["No CRC defined"]` |
| `test_error_window_words` | Blank uses built-in error-title regex |
| `test_popup_grace` | `5` seconds a dialog box without such a word may stay (a game's start box its starter answers); `0` fails it at once |
| `test_black_rechecks`, `test_black_recheck_gap` | `3` more looks, `2` seconds apart, at a screen that looked black before it counts as black; `0` rechecks judges the first look |
| `test_screenshot_width`, `test_results_dir` | `480`; blank uses `.spindoctor/tests` |
| `test_hyperspin_timeout`, `test_skip_intro_video` | `180` seconds, `true` |
| `test_ignore_hyperspin_log` | Empty list of harmless log substrings; HyperSpin 1.5's `Error intializing joysticks` is left out without it while HyperSpin's `[P1 Joystick]` and `[P2 Joystick]` are `Enabled=false` ([troubleshooting](troubleshooting.md#launch-tests)) |
| `test_cleanup` | `report`; alternatives `remove`, `off` |
| `test_cleanup_skip` | `cache`, `RocketLauncher\Data\Statistics`; statistics/extraction folders, HyperSpin's `Media` and `Databases`, and SpinDoctor's own folders also protected, whatever the list says |

See [launch tests](workflows.md#launch-tests) before enabling cleanup removal.

## GUI state

`ui_scale` defaults to `1.0` (range 0.6–2.0), `output_visible` to `true`.
`gui_window_geometry`, `gui_window_dpi_scale`, `gui_window_maximized` and
`gui_last_active_page` are managed automatically, and so is `tools_menu_dir`,
the folder `install-tools --output-dir` put Tools-menu helpers in. Unused keys in older configs,
such as `gui_last_active_tab` and `gui_last_systems`, are ignored.

`gui_meta_subset`, `gui_meta_auto_best`, and `gui_curate_regions` retain form
preferences. `gui_gm_title_design` and `gui_gm_recording` hold the Generate Media
page's title design (style, font, colors, and effect) and recording settings (games,
seconds, waits, sound, picture, size, and keys); a value that isn't valid is
ignored. Apply, and the options that replace info or media, ask the sources
again, or remove games, are never persisted.
`curate_keep_files` holds, by system, the names of the files unchecked in the
GUI's list of extra copies; `curate` leaves them alone.

## Filesystem considerations

Synthetic-wheel media uses hardlinks where possible. Default `auto` falls back
to copies on another filesystem or FAT32/exFAT; `--media-mode copy` makes that
explicit. Hardlinks save space but share bytes, so in-place editing affects both
names. Do not mistake linked media for an independent backup.

## Environment variables

| Variable | Effect |
|---|---|
| `SPINDOCTOR_NO_UPDATE_CHECK=1` | Disable GUI GitHub release checks |
| `SPINDOCTOR_DISABLE_SINGLETON=1` | Bypass GUI lock; avoid concurrent cabinet writers |
| `PYTHONIOENCODING`, `PYTHONUNBUFFERED` | Worker encoding/streaming, managed internally where needed |

More on [storage](spindoctor-files.md) and [GUI controls](gui.md).
