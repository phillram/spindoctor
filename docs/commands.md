# Command reference

Generated from the current CLI. Use `spindoctor <command> --help` for argument
types, defaults and full behavior; use the [cheatsheet](cli-cheatsheet.md) for recipes.
Windows binary users substitute `spindoctor-cli` for `spindoctor`.

## Safety

- Cabinet writers generally preview until `--apply`. Preview can still populate
  caches or write explicitly requested reports; it is not a filesystem sandbox.
- Settings and list commands can save immediately, including `config`, `ignore`,
  `match` and `emulator-title set`. Check their help. `fav add`, `fav remove`,
  `fav sync` and `install-tools` preview until `--apply`, like other cabinet
  writers.
- Undo, restore, scheduling and live Toolkit actions have command-specific
  gates, not one universal Apply policy.
- A command that changes something exits with 1 when any part of it failed,
  after doing the rest, and History shows it as failed. Reports list what they
  couldn't read and exit with 0.
- `doctor` and `self-doctor` exit with 2 when a check failed, and `test` when a
  game did. History shows that as problems found, not as a failed command.
- `--all` leaves out the Main Menu, whose entries are wheels, not games. Only
  commands for logos and videos include it: `media-scan`, `check-videos`,
  `find-orphan-media`, and `preview`.
- `fetch-meta` and `fetch-media` list the games and files their source couldn't
  give, and exit with 1 when the source stopped the run, every lookup failed, a
  file couldn't be saved on this PC, or the one `--game` asked for failed.
- Toolkit shutdown/restart, exit-to-Windows, resolution and LED-board reset are
  **live actions**, not dry runs. Shutdown/restart force-close Windows apps.
- `curate --action delete`, orphan-media deletion, scrub and cleanup can remove
  data. An Apply flag does not promise undo.
- Keep an independent backup. Multi-file changes are not transactions; Stop,
  crashes and power loss can leave partial work. See [recovery](workflows.md#recovery-from-mistakes).

## Commands

Each entry lists its summary and accepted option names. Subcommands are indented.
Options belong to the command on that line, not its children.


## `add-pc-system`

Add a wheel of PC or Steam games, or the new games of one.

Arguments: `SYSTEM_NAME`.

Options: `--rename/--no-rename`, `--no-interactive`, `--no-menu`, `--no-system-media`, `--no-db`, `--no-game-media`, `--no-pclauncher`, `--overwrite-pclauncher`, `--remove-missing`, `--pick-media`, `--source`, `--apply`, `--output-dir`, `--verbose`, `--help`.


## `add-system`

Add a console, such as PS3 or Dreamcast, or the new games of one.

Arguments: `SYSTEM_NAME`.

Options: `--no-menu`, `--no-system-media`, `--no-db`, `--no-game-media`, `--pick-media`, `--source`, `--apply`, `--output-dir`, `--help`.


## `audit`

Find games with no ROM, info, or art, and ROMs on no wheel.

Options: `--system/-s`, `--all`, `--no-media`, `--no-fuzzy`, `--detailed`, `--report/-r`, `--show-matched`, `--json`, `--help`.


## `autorefresh`

Refresh Favorites, Recently Played, and Most Played at each Windows login.

Options: `--help`.

- `autorefresh remove`: Turn the login refresh off. The wheels stay as they are. Options: `--apply`, `--help`.
- `autorefresh schedule`: Turn the login refresh on, or update it. Options: `--delay-minutes`, `--apply`, `--help`.
- `autorefresh status`: Show the three wheels, when each was refreshed, and the login refresh. Options: `--json`, `--help`.

## `backup`

Back up or restore the SpinDoctor library.

Options: `--help`.

- `backup create`: Back up your setup, or the parts of it you pick. Options: `--target`, `--include`, `--label`, `--apply`, `--json`, `--verbose`, `--help`.
- `backup info`: Show what's inside a backup. Options: `--backup`, `--help`.
- `backup list`: List the backups in a folder. Options: `--target`, `--json`, `--help`.
- `backup restore`: Put a backup back. Options: `--backup`, `--include`, `--use-current-paths`, `--overwrite`, `--keep-newer`, `--json`, `--apply`, `--verbose`, `--help`.
- `backup sidecar`: List and restore the per-modify ``.YYYYMMDD_HHMMSS.bak`` sidecars SpinDoctor's apply commands write next to each mutated file. Options: `--help`.
  - `backup sidecar list FILE`: List the automatic copies of FILE, newest first. Options: `--json`, `--help`.
  - `backup sidecar restore FILE`: Put back FILE from one of its automatic copies. Options: `--from`, `--apply`, `--help`.

## `batch-edit`

Change the info of many games at once.

Options: `--system/-s`, `--all`, `--filter`, `--game/-g`, `--set`, `--clear`, `--append`, `--prepend`, `--from-csv`, `--apply`, `--report`, `--undo`, `--list-manifests`, `--output-dir`, `--help`.


## `boot-intros`

Turn consoles' own start-up logos on or off, emulator by emulator.

Options: `--help`.

- `boot-intros list`: List the emulators with a start-up logo setting, and whether it is on. Options: `--help`.
- `boot-intros off NAMES`: Skip the consoles' start-up logos (all emulators, or the NAMEs given). Options: `--game-files`, `--apply`, `--help`.
- `boot-intros on NAMES`: Play the consoles' start-up logos (all emulators, or the NAMEs given). Options: `--game-files`, `--apply`, `--help`.

## `check-archive-ext`

Find ROM archives that RocketLauncher unpacks but can't find a game in.

Options: `--system/-s`, `--all`, `--report/-r`, `--help`.


## `check-discs`

Check multi-disc games, .m3u playlists and .cue/.gdi disc sheets.

Options: `--system/-s`, `--all`, `--report/-r`, `--help`.


## `check-videos`

Find videos HyperSpin shows black, can't play or plays silent, and fix them.

Options: `--system/-s`, `--all`, `--apply`, `--undo`, `--report/-r`, `--help`.


## `cleanup`

Audit and remove SpinDoctor caches, manifests, and temp files.

Options: `--help`.

- `cleanup audit`: Show how much space downloads, backups, and undo records take. Options: `--detail`, `--category/-c`, `--report`, `--older-than`, `--keep-recent`, `--json`, `--help`.
- `cleanup categories`: List what can be cleaned up, and what each part is for. Options: `--help`.
- `cleanup run`: Delete old downloads, backups, and undo records. Options: `--include/-i`, `--exclude/-x`, `--include-unsafe`, `--older-than`, `--keep-recent`, `--apply`, `--prune-empty-dirs`, `--yes/-y`, `--verbose`, `--help`.

## `clone`

Copy a game, with its ROM, info, and media, under a new name.

Options: `--system/-s`, `--game`, `--to`, `--display-name`, `--apply`, `--undo`, `--list-manifests`, `--output-dir`, `--verbose`, `--help`.


## `commands`

List every command and what it does.

Options: `--json`, `--help`.


## `config`

Show or update SpinDoctor configuration.

Options: `--help`.

- `config game-override`: Per-(system, game) overrides forcing a specific scraper game ID. Options: `--help`.
  - `config game-override clear SYSTEM_NAME GAME_NAME`: Forget the online IDs set for a game. Options: `--help`.
  - `config game-override list`: List the games with online IDs set by hand. Options: `--system`, `--json`, `--help`.
  - `config game-override set SYSTEM_NAME GAME_NAME`: Set a game's IDs at ScreenScraper, TheGamesDB, or Steam. Options: `--screenscraper-id`, `--thegamesdb-id`, `--steam-app-id`, `--help`.
- `config init`: Set up SpinDoctor step by step: asks for each folder. Options: `--help`.
- `config set KEY VALUE`: Change one of SpinDoctor's settings. Options: `--help`.
- `config show`: Show SpinDoctor's settings. Options: `--json`, `--help`.
- `config system`: Per-system overrides for ROM extensions, scraper IDs, layout, emulator. Options: `--help`.
  - `config system clear SYSTEM_NAME`: Put a system's own settings back to the standard. Options: `--help`.
  - `config system list`: List the systems with settings of their own. Options: `--help`.
  - `config system set SYSTEM_NAME`: Give a system settings of its own, such as its emulator. Options: `--screenscraper-id`, `--thegamesdb-id`, `--rom-extensions`, `--layout`, `--emulator`, `--rom-path`, `--launchbox-platform`, `--libretro-system`, `--help`.
- `config verify-credentials`: Test the logins for ScreenScraper and TheGamesDB. Options: `--ss-user`, `--ss-pass`, `--ss-devid`, `--ss-devpassword`, `--tgdb-key`, `--json`, `--help`.

## `curate`

Keep the best copy of each game, and put the extra copies away.

Options: `--system/-s`, `--all`, `--regions`, `--include-proto`, `--prefer-revision`, `--apply`, `--action`, `--yes`, `--files-from`, `--undo`, `--manifest`, `--list-manifests`, `--verbose`, `--help`.


## `diff`

Show what changed since a backup.

Arguments: `BACKUP_FOLDER`.

Options: `--component`, `--help`.


## `doctor`

Check the whole cabinet: folders, emulators, wheels, videos, and lights.

Options: `--apply`, `--repairs`, `--help`.


## `emulator-title`

Manage emulator window-title mappings for synthetic wheel launches.

Options: `--help`.

- `emulator-title list`: List the window titles SpinDoctor knows for each emulator. Options: `--help`.
- `emulator-title remove EMULATOR_NAME`: Put an emulator's window title back to the standard. Options: `--help`.
- `emulator-title set EMULATOR_NAME WINDOW_TITLE`: Say what an emulator's window is called, so RocketLauncher finds it. Options: `--help`.

## `fav`

Manage favorites: each wheel's own list and the cross-system Favorites wheel.

Options: `--help`.

- `fav add SYSTEM_NAME ROM_NAME`: Add a favorite to the game's own wheel, the Favorites wheel or both. Options: `--wheel`, `--display-name`, `--apply`, `--help`.
- `fav clear`: Empty the favorites list, and remove the Favorites wheel. Options: `--apply`, `--help`.
- `fav list`: List your favorites. Options: `--json`, `--help`.
- `fav rebuild`: Make or update the Favorites wheel, with its media. Options: `--media-mode`, `--apply`, `--verbose/-v`, `--help`.
- `fav remove SYSTEM_NAME ROM_NAME`: Remove a favorite from the game's own wheel and the Favorites wheel. Options: `--wheel`, `--apply`, `--help`.
- `fav sync`: Bring your favorites in line with the ones marked in HyperSpin. Options: `--verbose/-v`, `--apply`, `--help`.

## `fetch-media`

Download missing art and videos.

Options: `--system/-s`, `--all`, `--game/-g`, `--types`, `--source`, `--overwrite`, `--pick-media`, `--interactive/--auto-best`, `--skip-ambiguous`, `--threshold`, `--no-cache`, `--apply`, `--verbose/-v`, `--output-dir`, `--report`, `--no-fit`, `--help`.


## `fetch-meta`

Download missing game info, such as year, maker, and genre.

Options: `--system/-s`, `--all`, `--game/-g`, `--source`, `--all-games`, `--interactive/--auto-best`, `--skip-ambiguous`, `--threshold`, `--no-cache`, `--clear-cache`, `--apply`, `--output-dir`, `--help`.


## `fetch-steam-media`

Download one game's art and video from Steam.

Options: `--system/-s`, `--game/-g`, `--steam-id`, `--types`, `--video-index`, `--snap-index`, `--background-index`, `--artwork-index`, `--wheel-index`, `--overwrite`, `--output-dir`, `--hls-quality`, `--apply`, `--help`.


## `find-dupes`

Find extra copies of the same game.

Options: `--system/-s`, `--all`, `--cross-systems`, `--by-content`, `--report/-r`, `--help`.


## `find-global`

Find a game on any wheel by part of its name.

Arguments: `QUERY`.

Options: `--limit`, `--exact`, `--help`.


## `find-misplaced`

Find files that are in the wrong system's folder.

Options: `--system/-s`, `--all`, `--apply`, `--undo`, `--manifest`, `--verbose`, `--report/-r`, `--help`.


## `find-orphan-media`

Find art and videos of games you no longer have.

Options: `--system/-s`, `--all`, `--apply`, `--files-from`, `--yes`, `--json`, `--verbose`, `--report/-r`, `--help`.


## `fix-paths`

Change an old folder or drive letter in every settings file that names it.

Options: `--from`, `--to`, `--apply`, `--undo`, `--help`.


## `game`

List, remove, or reorder individual games within a system's wheel database.

Options: `--help`.

- `game list`: List a wheel's games, with their places. Options: `--system/-s`, `--verbose/-v`, `--help`.
- `game move GAME_NAME POSITION`: Move a game to a place on its wheel. Options: `--system/-s`, `--apply`, `--verbose/-v`, `--output-dir`, `--help`.
- `game move-down GAME_NAME`: Move a game down one place on its wheel. Options: `--system/-s`, `--apply`, `--verbose/-v`, `--output-dir`, `--help`.
- `game move-up GAME_NAME`: Move a game up one place on its wheel. Options: `--system/-s`, `--apply`, `--verbose/-v`, `--output-dir`, `--help`.
- `game remove GAME_NAME...`: Take games off a wheel. Their files stay. Options: `--system/-s`, `--apply`, `--verbose/-v`, `--remove-pclauncher`, `--output-dir`, `--help`.
- `game save-order`: Save a wheel's games in an order of your own. Options: `--system/-s`, `--order-file`, `--apply`, `--output-dir`, `--help`.
- `game sort`: Sort a wheel by name. Options: `--system/-s`, `--by`, `--apply`, `--verbose/-v`, `--output-dir`, `--help`.

## `generate-config`

Write RocketLauncher's settings for each system, and HyperSpin's main menu.

Options: `--all`, `--system/-s`, `--rl/--no-rl`, `--main-menu/--no-main-menu`, `--db-stubs/--no-db-stubs`, `--global-emulators/--no-global-emulators`, `--overwrite-global`, `--apply`, `--output-dir`, `--help`.


## `generate-media`

Make the wheel pictures, videos and screenshots a wheel is missing.

Options: `--help`.

- `generate-media delete BATCH`: Delete a staged batch: its folder, with every file in it. Options: `--stage-dir`, `--apply`, `--help`.
- `generate-media fonts`: List the fonts installed on this PC, by the name --font takes. Options: `--find`, `--help`.
- `generate-media launch-screens`: Make RocketLauncher launch screens from each game's own media. Options: `--system/-s`, `--all`, `--game/-g`, `--picture`, `--frame`, `--art`, `--no-logo`, `--wheel-screen/--no-wheel-screen`, `--stage-dir`, `--verbose/-v`, `--overwrite`, `--put-in`, `--apply`, `--help`.
- `generate-media list`: Show what each wheel is missing, judged the way HyperSpin looks for it. Options: `--system/-s`, `--all`, `--game/-g`, `--details`, `--json`, `--csv`, `--help`.
- `generate-media menu-video`: Make a wheel's Main Menu video from its own game videos. Options: `--system/-s`, `--all`, `--game/-g`, `--count`, `--seconds`, `--from`, `--size`, `--stage-dir`, `--overwrite`, `--put-in`, `--apply`, `--help`.
- `generate-media placeholders`: Make "No video found" placeholders for games with no video and no still. Options: `--system/-s`, `--all`, `--game/-g`, `--no-video-clip`, `--kind`, `--background`, `--text`, `--show-hidden`, `--redo`, `--stage-dir`, `--verbose/-v`, `--put-in`, `--apply`, `--help`.
- `generate-media put-in BATCH`: Copy a staged batch into HyperSpin's media (default: the newest with something to put in). Options: `--system/-s`, `--game/-g`, `--stage-dir`, `--all`, `--overwrite`, `--verbose/-v`, `--apply`, `--help`.
- `generate-media record`: Launch games and record the videos (or stills) a wheel is missing. Options: `--system/-s`, `--game/-g`, `--count`, `--seconds`, `--wait`, `--settle`, `--minutes`, `--stop-after-failures`, `--screenshots`, `--skip-stills`, `--no-sound`, `--crop`, `--size`, `--press`, `--play`, `--keys-file`, `--show-hidden`, `--no-copy`, `--cleanup`, `--resume`, `--stage-dir`, `--verbose/-v`, `--yes/-y`, `--overwrite`, `--put-in`, `--apply`, `--help`.
- `generate-media remove`: Take placeholders (and drawn titles) out of HyperSpin's media again. Options: `--system/-s`, `--all`, `--game/-g`, `--kind`, `--apply`, `--help`.
- `generate-media stages`: List the staged batches, newest first. Options: `--stage-dir`, `--json`, `--help`.
- `generate-media tidy`: Take files that real media replaced out of the placeholder lists. Options: `--system/-s`, `--all`, `--game/-g`, `--apply`, `--help`.
- `generate-media undo`: Take the last put-in, or only some games' files, out of HyperSpin's media again. Options: `--system/-s`, `--game/-g`, `--apply`, `--help`.
- `generate-media wheel-pictures`: Make wheel pictures for games that have none. Options: `--system/-s`, `--all`, `--game/-g`, `--style`, `--font`, `--colors`, `--effect`, `--glow-color`, `--size`, `--letters`, `--show-hidden`, `--redraw`, `--no-copy`, `--count`, `--stage-dir`, `--verbose/-v`, `--overwrite`, `--put-in`, `--apply`, `--help`.

## `ignore`

Manage per-system and global ignore lists.

Options: `--help`.

- `ignore add GAME_NAME...`: Add one or more games to the ignore list. Options: `--system/-s`, `--help`.
- `ignore clear`: Empty the ignore list. Options: `--system/-s`, `--yes`, `--help`.
- `ignore list`: List all ignored games. Options: `--system/-s`, `--help`.
- `ignore remove GAME_NAME...`: Remove games from the ignore list. Options: `--system/-s`, `--help`.

## `inspect`

Show every file of a game: its ROM, art, and videos.

Options: `--system/-s`, `--game/-g`, `--all`, `--format`, `--output/-o`, `--no-path`, `--help`.


## `install-tools`

Install the HyperSpin helpers you pick with --tool, one by one.

Options: `--tool`, `--output-dir`, `--add-to-system`, `--after-intro-minutes`, `--apply`, `--help`.


## `introvideo`

Manage the pool of intro videos HyperSpin plays on boot.

Options: `--help`.

- `introvideo add SOURCES`: Add one or more videos to the intro pool. Options: `--apply`, `--help`.
- `introvideo convert FILENAMES`: Convert intro videos HyperSpin can't play into MP4s it plays. Options: `--max-size`, `--apply`, `--help`.
- `introvideo install-autorun`: Put in a new intro video after each Windows login. Options: `--delay-minutes`, `--apply`, `--help`.
- `introvideo list`: List every intro video — enabled (in rotation) or disabled — and whether HyperSpin can play it. Options: `--help`.
- `introvideo remove FILENAMES`: Take one or more videos out of rotation (moved to Disabled\, never deleted). Options: `--apply`, `--help`.
- `introvideo restore FILENAMES`: Put one or more disabled videos back into rotation. Options: `--apply`, `--help`.
- `introvideo swap FILENAME`: Put in a random intro video, or the one you name. Options: `--apply`, `--help`.
- `introvideo uninstall-autorun`: Stop changing the intro video after each login. Options: `--apply`, `--help`.

## `launchbox-db`

The local copy of the LaunchBox Games Database (--source launchbox).

Options: `--help`.

- `launchbox-db status`: Show the local copy, and LaunchBox's current one. Options: `--offline`, `--json`, `--help`.
- `launchbox-db update`: Download LaunchBox's game database, for info and art without a login. Options: `--force`, `--apply`, `--help`.

## `ledblinky`

Generate and audit LEDBlinky controls.ini / Colors.ini.

Options: `--help`.

- `ledblinky admin-buttons`: Manage cabinet-level (admin) button colors across all Colors.ini entries. Options: `--help`.
  - `ledblinky admin-buttons set`: Set the color of the Exit, Pause, and Select buttons for every game. Options: `--player`, `--colors`, `--color`, `--count`, `--apply`, `--no-backup`, `--verbose`, `--help`.
- `ledblinky admin-leds`: Manage the admin LED buttons that stay lit *during gameplay*. Options: `--help`.
  - `ledblinky admin-leds add`: Add the admin LED buttons to games/consoles that don't have them. Options: `--emulator`, `--exit`, `--pause`, `--select`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky admin-leds randomize`: Give the Exit, Pause, and Select buttons random colors. Options: `--buttons`, `--seed`, `--emulator`, `--games`, `--game`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky admin-leds remove`: Remove the admin LED buttons (they go dark in-game). Options: `--emulator`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky admin-leds set`: Set uniform in-game admin colors/state across all games (default mode). Options: `--exit`, `--pause`, `--select`, `--search-off`, `--lmouse-off`, `--rmouse-off`, `--search-on`, `--lmouse-on`, `--rmouse-on`, `--system/-s`, `--emulator`, `--games`, `--game`, `--add-missing`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky admin-leds show`: Print which admin buttons light in-game, and in what colors. Options: `--emulator`, `--by-console`, `--help`.
- `ledblinky audit`: Show LEDBlinky coverage of the wheel games: covered / can be added / no data. Options: `--system/-s`, `--all-roms`, `--report`, `--help`.
- `ledblinky check`: Find LedBlinky process hooks in HyperSpin's menu settings, and wheel sections it can't reach. Options: `--menus`, `--help`.
- `ledblinky colors`: Manage named color definitions in Color-RGB.ini. Options: `--help`.
  - `ledblinky colors add NAME`: Add a color name. Options: `--hex`, `--rgb`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky colors brightness`: Make every color brighter or darker. Options: `--scale`, `--apply`, `--no-backup`, `--verbose`, `--help`.
  - `ledblinky colors edit COLOR_NAME`: Change or rename a color, everywhere it is used. Options: `--name`, `--hex`, `--rgb`, `--apply`, `--no-backup`, `--help`.
  - `ledblinky colors list`: List the color names, and what each one is. Options: `--help`.
  - `ledblinky colors normalize`: Change old color codes into color names. Options: `--apply`, `--no-backup`, `--verbose`, `--help`.
  - `ledblinky colors randomize`: Give each game its own random button colors. Options: `--system/-s`, `--game`, `--every-wheel`, `--seed`, `--apply`, `--no-backup`, `--verbose`, `--help`.
  - `ledblinky colors sync-players`: Give the other players the colors of player 1. Options: `--apply`, `--no-backup`, `--override`, `--verbose`, `--help`.
  - `ledblinky colors unify`: Light every lit button of a wheel or game in one color. Options: `--color`, `--system/-s`, `--game`, `--keep-admin`, `--apply`, `--no-backup`, `--verbose`, `--help`.
- `ledblinky fill-defaults`: Give games with no colors a standard set. Options: `--color`, `--buttons`, `--players`, `--admin-buttons`, `--admin-color`, `--override-uniform`, `--no-add-keys`, `--system`, `--apply`, `--no-backup`, `--verbose`, `--help`.
- `ledblinky fix`: Comment out LEDBlinky process hooks in HyperSpin's Search / Genre / Favorites menu settings. Options: `--apply`, `--output-dir`, `--no-backup`, `--menus`, `--help`.
- `ledblinky generate`: Add the missing LEDBlinky controls.ini and Colors.ini entries. Options: `--system/-s`, `--all-roms`, `--overwrite`, `--apply`, `--output-dir`, `--verbose`, `--help`.
- `ledblinky inspect-rom ROM_NAME`: Find out why a game's buttons don't light as set. Options: `--help`.
- `ledblinky lwax`: Make .lwax animation files that fit this cabinet, from LEDBlinkyInputMap.xml. Options: `--help`.
  - `ledblinky lwax batch`: Make the whole set of about 280 light animations. Options: `--output`, `--apply`, `--help`.
  - `ledblinky lwax calibrate`: Light each control a distinct, named color to map buttons to positions. Options: `--labels`, `--name`, `--output`, `--apply`, `--help`.
  - `ledblinky lwax cute`: Build a smooth multi-color cute_* animation, or a new colorway of one. Options: `--list`, `--json`, `--theme`, `--pattern`, `--color`, `--color2`, `--color3`, `--seed`, `--name`, `--output`, `--apply`, `--help`.
  - `ledblinky lwax fade`: Make an animation that fades from color to color. Options: `--color`, `--labels`, `--steps-per-leg`, `--duration-ms`, `--name`, `--output`, `--apply`, `--help`.
  - `ledblinky lwax flash-check PATHS`: Check how much light animations flash. Options: `--help`.
- `ledblinky patch-settings`: Choose the light animations, and turn unused buttons off. Options: `--fe-lwa`, `--ss-lwa`, `--game-lwa`, `--apply`, `--no-backup`, `--verbose`, `--help`.
- `ledblinky profiles`: Give every game a profile that lights only the buttons it can use. Options: `--apply`, `--no-backup`, `--verbose/-v`, `--help`.
- `ledblinky prune`: Remove the light settings of games on no wheel. Options: `--apply`, `--no-backup`, `--verbose`, `--json`, `--help`.
- `ledblinky setup`: Run the full MAME LED setup in one step: generate + sync-players. Options: `--all-roms`, `--overwrite`, `--all-steps`, `--apply`, `--no-backup`, `--verbose`, `--help`.
- `ledblinky undo [COPY]`: List the automatic copies of LEDBlinky's files, or put one back. Options: `--json`, `--apply`, `--help`.

## `lightgun`

Sinden / DemulShooter wiring for lightgun-enabled systems.

Options: `--help`.

- `lightgun audit`: Show gun wiring (INI hooks, User Functions) for every lightgun system in config. Options: `--help`.
- `lightgun configure`: Start DemulShooter with a system's games. Options: `--system/-s`, `--target`, `--extra-args`, `--apply`, `--verbose`, `--help`.
- `lightgun detect`: Detect installed lightgun gear and pre-wired systems. Options: `--apply`, `--verbose`, `--help`.

## `mainmenu`

Inspect and edit the HyperSpin Main Menu (top-level system wheel).

Options: `--help`.

- `mainmenu add SYSTEM`: Put SYSTEM on the main menu. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu down SYSTEM`: Move SYSTEM down one place. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu edit`: Change the main menu step by step in a terminal. Options: `--output-dir`, `--help`.
- `mainmenu hide SYSTEM`: Hide SYSTEM on the main menu. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu remove SYSTEM`: Take SYSTEM off the main menu. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu reorder SYSTEM POSITION`: Move SYSTEM to a place on the main menu: 1 is the first. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu set-order ORDER_FILE`: Put the menu in the order of ORDER_FILE, one system per line. Options: `--rest`, `--apply`, `--output-dir`, `--help`.
- `mainmenu show SYSTEM`: List the main menu, or show SYSTEM again after Hide. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu sort STRATEGY`: Sort the menu: alpha, manufacturer, or year. Options: `--apply`, `--output-dir`, `--help`.
- `mainmenu up SYSTEM`: Move SYSTEM up one place. Options: `--apply`, `--output-dir`, `--help`.

## `mame-inputs`

List MAME games' real controls and keys by running MAME with no window; flag keys the panel can't send and keys two controls share.

Arguments: `GAMES`.

Options: `--wheel/-w`, `--mame`, `--rompath`, `--panel-keys`, `--players`, `--controls`, `--timeout`, `--report`, `--work-dir`, `--keep-work-dir`, `--help`.


## `match`

Manage cached metadata match decisions.

Options: `--help`.

- `match candidates`: List the online games that one of yours could be, the most alike first. Options: `--system/-s`, `--game/-g`, `--source`, `--json`, `--help`.
- `match clear`: Forget saved match choices, so the games are looked up again. Options: `--system/-s`, `--game/-g`, `--yes`, `--help`.
- `match list`: List the saved match choices. Options: `--system/-s`, `--json`, `--help`.
- `match set CHOICE`: Save which online game one of yours is, or that it has none. Options: `--system/-s`, `--game/-g`, `--help`.

## `media-add`

Add a picture, video, or sound from this PC to a game.

Options: `--system/-s`, `--game/-g`, `--type`, `--file`, `--move`, `--overwrite`, `--output-dir`, `--apply`, `--help`.


## `media-scan`

Add a folder of art or videos to the games they belong to.

Arguments: `SOURCE_DIR`.

Options: `--system/-s`, `--all`, `--detail`, `--types`, `--no-recursive`, `--report`, `--apply`, `--action`, `--overwrite`, `--output-dir`, `--json`, `--undo`, `--manifest`, `--list-manifests`, `--verbose`, `--help`.


## `migrate`

Move or copy the library to another drive.

Options: `--target`, `--include`, `--systems`, `--apply`, `--keep-source`, `--verify`, `--no-update-config`, `--preserve-names`, `--undo`, `--list-manifests`, `--json`, `--verbose`, `--help`.


## `organize`

Make wheels by genre, year, letter, and maker, or give each game a folder.

Arguments: `SYSTEM_NAME`.

Options: `--no-sort`, `--axes`, `--overwrite-sort`, `--restructure`, `--apply`, `--undo`, `--manifest`, `--help`.


## `pc-fix-exe`

Correct the program a PC game starts.

Arguments: `SYSTEM_NAME`, `GAME`.

Options: `--exe`, `--list-candidates`, `--apply`, `--help`.


## `pc-rename`

Look for new and changed games of a PC wheel.

Arguments: `SYSTEM_NAME`.

Options: `--no-pclauncher`, `--overwrite-pclauncher`, `--no-interactive`, `--apply`, `--verbose`, `--help`.


## `pc-set`

Change how PC games start and close.

Arguments: `SYSTEM_NAME`, `GAME`.

Options: `--set`, `--from-csv`, `--apply`, `--output-dir`, `--help`.


## `play-times`

Stop RocketLauncher losing play times, and repair the lost ones.

Options: `--apply`, `--undo`, `--manifest`, `--help`.


## `preview`

Make a picture sheet of a wheel's art.

Options: `--system/-s`, `--all`, `--output-dir/-o`, `--format`, `--columns`, `--include-missing`, `--game`, `--open`, `--media-dir`, `--help`.


## `recent`

Manage the Recently Played wheel (auto-derived from RocketLauncher stats).

Options: `--help`.

- `recent clear`: Remove the Recently Played wheel. Options: `--target-system`, `--apply`, `--help`.
- `recent list`: List the games you played last. Options: `--limit`, `--json`, `--help`.
- `recent rebuild`: Make or update the Recently Played wheel. Options: `--limit`, `--target-system`, `--media-mode`, `--apply`, `--verbose/-v`, `--help`.

## `rename`

Rename a game, with its ROM, info, and media.

Options: `--system/-s`, `--game`, `--to`, `--display-name`, `--apply`, `--undo`, `--list-manifests`, `--output-dir`, `--verbose`, `--help`.


## `repath-system`

Change the folder of a PC wheel's games after you moved them.

Arguments: `SYSTEM_NAME`.

Options: `--rom-path`, `--apply`, `--help`.


## `report`

Write a report on the whole library.

Options: `--system/-s`, `--all`, `--format`, `--output/-o`, `--no-media`, `--no-fuzzy`, `--help`.


## `rl-settings`

Check RocketLauncher's main settings file, or restore a good copy.

Options: `--restore`, `--apply`, `--help`.


## `scrub`

Delete data from the cabinet, such as favorites and play statistics.

Options: `--favorites`, `--stats`, `--hs-favorites`, `--backup-dir`, `--system/-s`, `--game/-g`, `--keep-game`, `--apply`, `--help`.


## `scrub-restore`

Put back what scrub deleted, from its backup.

Arguments: `BACKUP_PATH`.

Options: `--apply`, `--help`.


## `self-doctor`

Check SpinDoctor itself, not the cabinet.

Options: `--fix`, `--help`.


## `stats`

Show how complete each system's info and art are.

Options: `--system/-s`, `--all`, `--help`.


## `stats-report`

Playtime / launch-stats reporting from RocketLauncher.

Options: `--system`, `--top`, `--by-system`, `--recent`, `--export`, `--json`, `--help`.

- `stats-report build-wheel`: Make or update the Most Played wheel. Options: `--limit`, `--target-system`, `--media-mode`, `--output-dir`, `--apply`, `--verbose/-v`, `--help`.
- `stats-report clear-wheel`: Remove the Most Played wheel. Options: `--target-system`, `--apply`, `--help`.

## `systems`

List your systems.

Options: `--pc-only`, `--json`, `--help`.


## `test`

Launch games through RocketLauncher, the way HyperSpin does, and judge them.

Options: `--system/-s`, `--all-systems`, `--genre`, `--game/-g`, `--all`, `--count`, `--per-system`, `--seed`, `--include-skipped`, `--seconds`, `--resume`, `--only-failed`, `--run`, `--recover`, `--list-runs`, `--json`, `--verbose/-v`, `--with-hyperspin`, `--play-intro`, `--leave-hyperspin-open`, `--cleanup`, `--apply`, `--help`.


## `theme-apply`

Replace HyperSpin's own art with a theme pack.

Arguments: `SOURCE_DIR`.

Options: `--target`, `--systems`, `--apply`, `--undo`, `--revert-system`, `--list-manifests`, `--verbose`, `--help`.


## `theme-fill`

Install a blank theme zip for every game that has a video but no theme.

Options: `--system/-s`, `--all`, `--default`, `--screen`, `--refit`, `--apply`, `--verbose/-v`, `--help`.


## `theme-pack-create`

Save HyperSpin's own art as a theme pack.

Arguments: `OUTPUT_DIR`.

Options: `--target`, `--help`.


## `theme-scan`

List HyperSpin's own art.

Options: `--system/-s`, `--keyword/-k`, `--output/-o`, `--help`.


## `toolkit`

Cabinet helpers for a Toolkit wheel or HyperSpin's Tools menu.

Options: `--help`.

- `toolkit exit-to-windows`: Close HyperSpin and go to the Windows desktop, after a countdown. Options: `--seconds`, `--help`.
- `toolkit hyperspin-4gb`: Let HyperSpin use 4 GB of memory instead of 2 GB. Options: `--exe`, `--off`, `--json`, `--apply`, `--help`.
- `toolkit hyperspin-watchdog`: Restart HyperSpin at a quiet moment before its memory runs out. Options: `--settings`, `--self-test`, `--help`.
- `toolkit idle-tour`: Make HyperSpin's idle mode visit random consoles. Options: `--settings`, `--self-test`, `--help`.
- `toolkit idle-tour-settings`: Show or change the idle tour's settings. Options: `--settings`, `--enabled/--disabled`, `--games-per-console`, `--console-minutes`, `--consoles-on-main-menu`, `--main-menu-minutes`, `--tour-max-minutes`, `--no-video-seconds`, `--skip-repeat-videos/--play-repeat-videos`, `--repeat-seconds`, `--return-spin-min`, `--return-spin-max`, `--return-spin-ms`, `--stall-minutes`, `--skip`, `--help`.
- `toolkit reset-button-lights`: Stop Ultimarc PAC-LED64 boards flashing on their own. Options: `--dll`, `--no-note`, `--help`.
- `toolkit restart`: Close HyperSpin, then restart Windows, after a countdown. Options: `--seconds`, `--help`.
- `toolkit restart-button-lights`: Restart LEDBlinky, for buttons frozen on one color. Options: `--no-note`, `--help`.
- `toolkit set-resolution`: Put Windows back to HyperSpin's resolution. Options: `--width`, `--height`, `--no-note`, `--help`.
- `toolkit shutdown`: Close HyperSpin, then shut Windows down, after a countdown. Options: `--seconds`, `--help`.

## `tools-audit`

List the other arcade programs on this PC.

Options: `--extra-path`, `--max-depth`, `--show-unknown`, `--report`, `--help`.


## `undo`

Undo one change, whichever command made it.

Arguments: `[RECORD]`.

Options: `--list`, `--json`, `--system/-s`, `--apply`, `--help`.


## `uninstall-tools`

Remove the helper programs install-tools put in.

Options: `--tool`, `--add-to-system`, `--output-dir`, `--apply`, `--help`.


## `update-db`

Bring the wheels in line with your ROM folders.

Options: `--system/-s`, `--all`, `--game/-g`, `--add-missing/--no-add-missing`, `--remove-orphans`, `--apply`, `--output-dir`, `--strip-variant-tags/--keep-variant-tags`, `--help`.


## `verify`

Check ROMs against a No-Intro, Redump, or TOSEC DAT file.

Options: `--system/-s`, `--dat`, `--show-good`, `--match`, `--help`.


## `wheel-start`

Show or change where HyperSpin wheels start: first, last or random game.

Options: `--system/-s`, `--all`, `--set`, `--apply`, `--help`.
