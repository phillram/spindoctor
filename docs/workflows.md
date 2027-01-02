# Workflows

CLI examples use the pip name `spindoctor`; binary users use `spindoctor-cli`.
Preview cabinet changes first, then repeat with `--apply`. Check
[exceptions](commands.md#safety), and keep an independent backup.

## Adding your first system

Finish [setup](setup.md), confirm games launch in RocketLauncher, then:

```text
spindoctor systems
spindoctor add-system "Nintendo Entertainment System"
spindoctor add-system "Nintendo Entertainment System" --apply
spindoctor doctor
```

Use **GUI → Systems → New system** for the same workflow. Unknown extensions/shared folders
need [system overrides](configuration.md#per-system-overrides).

To see the files before they go in, add `--output-dir D:\Staged` to the `--apply` run.
HyperSpin's files go there laid out like the HyperSpin folder (`Databases`, `Media`,
`Settings`, with a copy of the Main Menu), and `add-pc-system`'s RocketLauncher files
under `D:\Staged\RocketLauncher`. Nothing is written in the live folders; copy the
staged ones over when they look right.

## Daily wheel refresh

```text
spindoctor fav rebuild --apply
spindoctor recent rebuild --apply
spindoctor stats-report build-wheel --apply
```

Or use **Custom Wheels → Refresh checked**, install a Refresh All helper, or
turn on the refresh at login (`autorefresh schedule --apply`). Installing
SpinDoctor doesn't turn it on. [Helper setup](standalone-tools.md).

Most Played adds itself to the main menu the first time it is built, and a
refresh never puts a wheel back that you took off. `mainmenu add "Most Played"`
or **Add checked to main menu** does.

### Favorites

`fav add SYSTEM GAME --apply` puts the game on its own wheel's HyperSpin
favorites list: `Databases/<System>/favorites.txt`, what the Favorites button
inside that wheel shows. The game must be on the wheel; the list keeps its
bytes and line breaks, and a new one is CRLF. `--wheel favorites` puts it on
the cross-system Favorites wheel only, `--wheel both` on both. `fav remove`
takes it off both unless `--wheel own` or `--wheel favorites` says which. Off
its own wheel means every place HyperSpin marks it: `favorites.txt`, the
`_Favorites.ini` list, and `favorite="1"` in the database (backed up first).
Both preview without `--apply`; in the GUI they follow Apply changes.

`fav sync` makes the cross-system list follow HyperSpin's favorites, and every
`fav rebuild` does the same before it writes the Favorites wheel, also the one at
login:

- A game you marked in HyperSpin joins the list.
- A game that joined that way leaves once HyperSpin no longer marks it. One you
  added only to the Favorites wheel stays. For a list from before this version,
  SpinDoctor learns at the first sync which games HyperSpin marks, and only
  those can leave later.
- A game that is no longer in its system's database is left off the wheel but
  stays in the list, so it is back when the game returns.
- Nothing leaves when SpinDoctor can't tell: a drive that isn't connected, or a
  database or favorites list that is missing, empty, or unreadable. It says so
  instead. So when you take the last favorite of a wheel off in HyperSpin, that
  one stays until you remove it here.

Each run says what left and why, and a preview says what would. Before games leave,
the list is copied to `favorites.<date>.bak`, in `HyperSpin` in `backup_dir`, or beside
`favorites.json` when that isn't set.

Recent/Most Played read RocketLauncher statistics, not an independent
SpinDoctor play tracker.

### Clear test launches from the statistics

When test launches have skewed those statistics, clear them and keep the
games you played: `scrub --stats --keep-game "UFO 50" --keep-game "Metroid
Prime*" --backup-dir <folder> --apply` (or pick what to clear with `--system`
and `--game`; `*` and `?` work). It edits RocketLauncher's files in place:
each wheel's file loses those games and its total and top-ten lists are
rebuilt, and `Global Statistics.ini` follows. Run it with RocketLauncher
closed, then run the two rebuilds above. `scrub-restore <folder>` puts back
everything that run changed or deleted, wheels and themes included; give it
the `scrub-<timestamp>` folder, or the folder that is in for the newest one.
Files that changed since the scrub, such as newer play statistics, are first
copied to a `before-restore-<timestamp>` folder beside it, which
`scrub-restore` takes too. HyperSpin's own favorites are marked again in the
databases you have now, so later edits stay. In the GUI it's **Custom Wheels →
Reset favorites or play statistics**: Play statistics of "Every game except these", with the games' names.

![Reset favorites or play statistics: what to clear, which games, the backup folder, and Restore](screenshots/07-custom-wheels-reset.png)

## Weekly maintenance

1. Back up settings and databases.
2. Run `doctor`, `audit --all`, `stats`, duplicate/disc/archive checks and DAT
   verification as needed. `doctor --apply` repairs only supported safe cases.
3. Preview `curate --system MAME --action archive`; inspect chosen variants
   before applying. `--action delete` is permanent.
4. Fetch missing metadata/media for source systems, not generated wheels;
   [generate](generate-media.md) what can't be fetched.
5. Refresh custom wheels and test representative games.

## Checking disc games

`check-discs --all` (or `--system <System>`) reads each wheel's game folders:
its RocketLauncher `Rom_Path` folders, else `<roms_dir>\<System>`. A folder other
wheels share is read only for the wheel it is named after. It changes nothing.

| Finding | What it means |
|---|---|
| FAIL `sheet-missing-file` | A `.cue` `FILE` line or a `.gdi` track line names a file that isn't beside the sheet, often after the sheet or the file was renamed. The emulator can't open the disc, and chdman stops on the sheet. When one file there fits (the sheet's own name, or the same track number), the finding names it: correct the line. |
| FAIL `sheet-track-count` | A `.gdi`'s first line gives another number of tracks than it lists. |
| WARN `sheet-track-past-end` | A `.cue` track starts at or past the end of its `BINARY` file: the dump is cut short, and those tracks (often CD music) are missing. The game may still start; only a complete dump fixes it. |
| WARN `sheet-unquoted-name` | A file name with spaces but no quotes. Tools that read the sheet word by word, chdman among them, take only its first word. |
| WARN `sheet-name-case` | The file is there in another case. Windows finds it; a file system that tells case apart doesn't. |
| FAIL `playlist-references-missing` | An `.m3u` line names a file that isn't there. |
| WARN `missing-disc` | A folder has `Game (Disc 3)` but no `Game (Disc 2)`. |
| INFO | Games the wheel lists once per disc, disk or side, with how to show each once (below). |

Only sheets on disk are read: a sheet inside a `.zip`, `.7z` or `.rar` isn't.

### One entry per game

A wheel that lists `Game (Disc 1)` and `Game (Disc 2)` (or `(Disk 1 Side A)`,
`(Side B)`) shows one game several times. `check-discs` names those games per
wheel, and says when an `.m3u` there already plays the later discs. To show
each game once:

- **A playlist**, where the emulator takes `.m3u` files (DuckStation and
  RetroArch's disc cores do): `Game (Disc 1).m3u` beside the discs lists their
  file names, one per line, relative to the playlist (Genesis Plus GX didn't
  start games whose playlist held full paths). Put `m3u` first in the
  emulator's `Rom_Extension`, so RocketLauncher starts the playlist for the
  entry `Game (Disc 1)`. Keep that entry, whose media and statistics stay,
  and remove the others with `game remove`.
- **The boot disc's entry**, elsewhere: keep `Game (Disc 1)` and change discs
  from RocketLauncher's Pause menu, which lists the discs it finds by the
  entry's name. The Pause menu must be on for the wheel, and the module needs
  a disc-change step.

Keep one entry per disc for games whose discs each start on their own
(compilations, a second scenario): a running game can't switch to them.

Plain `update-db` then doesn't put the later discs back. It leaves out each
disc file that an `.m3u` in its folder plays as part of another game, and
says how many. The playlist's boot disc stays a game: the file named like the
playlist (`Game (Disc 1).chd` for `Game (Disc 1).m3u`), else the lowest disc,
for a playlist the wheel doesn't start itself (a module that writes
`Game.m3u` at each start). A `Game.m3u` the wheel starts (`m3u` in
`Rom_Extension`) is the game's only entry. `--game` adds a named disc anyway.

## Filling game details from a list

When no source knows a wheel's games (mods, homebrew, a wheel you built),
keep their details in a spreadsheet and save it as CSV: a `game` column with
each game's name as the database has it, and one column per field.

```text
game,year,manufacturer,genre
Aliens TC,1994,Justin Fisher,Shooter
Crossing Acheron,1994,John Anderson (Dr. Sleep),
```

```text
spindoctor batch-edit --system Doom --from-csv doom-details.csv
spindoctor batch-edit --system Doom --from-csv doom-details.csv --apply
```

To start from what the wheel has, run
`batch-edit --system Doom --filter missing=genre --report doom-details.csv`: without a
change it only lists the games that match, in a file `--from-csv` reads.

The columns are the fields `batch-edit` knows (`description`, `genre`,
`year`, `manufacturer`, `rating`, `players`), in any case. An empty cell
leaves the field as it is; `--clear` empties one. Comma, tab or semicolon
separated, UTF-8 (with or without BOM) or Windows-1252.

- A game that isn't in the database is listed, with the name it may mean,
  and left out; the run then ends with exit code 1. A name in another case
  matches when only one game has it.
- Two rows for one game, a column that isn't a field, or a value with a line
  break stop the run before anything is written.
- Only the changed fields' text and `<lastlistupdate>` change in the XML. A
  field the game has no element for goes in beside its others.
- `--apply` backs up the list and writes an undo manifest, as any
  `batch-edit` does; `--output-dir` writes the edited list under another
  folder instead, and `--report` saves the changes as a CSV.

## Backup & restore

```text
spindoctor backup create --target E:\Backups --label weekly --include settings,databases
spindoctor backup create --target E:\Backups --label weekly --include settings,databases --apply
spindoctor backup list --target E:\Backups
spindoctor backup info --backup E:\Backups\<backup-folder>
spindoctor backup restore --backup E:\Backups\<backup-folder>
spindoctor backup sidecar list
```

Replace the placeholder with the actual folder. `backup create --json` says how large
each part is, and makes nothing. `backup list` also takes the folder of one backup. Full snapshots default to all
components: ROMs, databases, media, HyperSpin itself, emulators, RocketLauncher,
LEDBlinky, and SpinDoctor settings. HyperSpin itself (`hyperspin-app`) is
`HyperSpin.exe`, `Settings`, and everything else beside `Databases` and `Media`.
`hyperspin` means databases and media only. The GUI calls it **HyperSpin program and
settings**.

Not in any backup: Windows drivers and runtimes, ROM folders RocketLauncher reads
that are outside the folders in Setup, and PC games outside them. The preview and
the end of the backup name the ones it finds, so back those up separately.

Backups are ordinary directories with manifests. A file that can't be read
doesn't stop the rest. `backup list` shows each backup's status:

| Status | Meaning |
| --- | --- |
| complete | Everything it should have was copied. |
| incomplete | Some files, or a whole folder such as one on an unplugged drive, couldn't be copied. `backup info` names them. |
| unfinished | It was cut off, or is still being made. Only the parts `backup info` lists are whole. |
| unchecked | An older version of SpinDoctor made it, and didn't note whether everything was copied. It can be restored. |
| damaged | Its `manifest.json` can't be read, so it can't be restored. |

The `Settings` folder in a backup holds your scraper passwords and keys as plain
text, because a restore needs them. Keep the backup somewhere private.

Restore previews first. It says how many files each part replaces, and how many it
keeps because the backup doesn't have them. `--overwrite` replaces files that are
there now, including ones you changed since the backup. Files the backup doesn't
have stay. The current folder is kept until the copy is complete and put back if
the copy fails. When the drive has no room for both, or the folder has linked
folders in it, files are replaced one at a time. When the backup can't fit even
then, the preview says so and `--apply` stops before it changes anything. A part
that fails doesn't stop the others, and the end says which parts were restored.

If a restore was cut off, a folder ending in `.before-restore` is left beside the
restored one. It holds your files: don't delete it. `backup list` names it, and
restoring that part again with `--overwrite` puts them back. Until then, a new
backup of that part is marked incomplete. A folder ending in `.restoring` holds
only copies from the backup.

The current LEDBlinky files are saved first, as a new backup
(`...-before-restore`) in the same folder as the one you restore. When that folder
is full or read-only, they go to your backup folder, or else beside the LEDBlinky
folder. The end says where they are.

SpinDoctor's own settings are merged into the current ones. Without `--overwrite`, or
with `--overwrite --keep-newer`, files newer than the backup's stay. The GUI always
replaces the files in existing folders, after it has said how many, and keeps newer
settings unless you untick that. `--use-current-paths` restores to the folders
configured on this PC and keeps those folder settings. A folder from the backup
that doesn't exist on this PC is never put in the settings, and a folder set here
stays when the backup has none. After such a restore, the end names the HyperSpin
and RocketLauncher settings files that still hold the old paths, and gives the
`fix-paths` command that changes them.
Keep the backup outside the source tree. A backup inside a folder it restores to
can't be restored from there: the preview says to move it first. `backup list` marks
a backup incomplete when a part was deleted from it.

![The Backup & Restore page](screenshots/14-backup-restore.png)

## Migration

**Same drive letters on a new PC:** point configuration at the existing folders;
no move is needed. Restore drivers, runtimes and startup tasks separately.

**New drive on the same PC:**

```text
spindoctor migrate --target E:\Cabinet --keep-source --verify
spindoctor migrate --target E:\Cabinet --keep-source --verify --apply
spindoctor doctor
```

Copy mode keeps the source while verifying the copy. Without `--keep-source`,
migration moves files. Components include ROMs, HyperSpin, emulators,
RocketLauncher and LEDBlinky. A folder inside another one being moved, such as
Emulators, RocketLauncher or LEDBlinky inside the HyperSpin folder, moves with
it and keeps its place there. Settings that point into a moved folder, such as
the MAME program, the startup video, and a system's own ROM folder, follow too;
the plan lists each one. Do not remove originals
until launch checks pass. Undoing a copy deletes it, so `migrate --undo` refuses
once an original is gone, the copy holds files the original doesn't, or
SpinDoctor's settings use the copy.

A target folder that already holds files stops the whole run before anything
moves. If a stopped run left them, the message names that run, and undoing it
clears them. `--systems` only works for a copy: SpinDoctor looks for every system in one
games folder, so a move takes the whole folder. For several systems, repeat
`--systems`, or separate the names with commas; a system with a comma in its name
needs its own `--systems`. A move within one drive needs no
free space, unless a program has a file in the folder open. The folder is then
copied, and the move stops if there is no room for that.

A copy leaves every setting on the old folders, and ends with the one `fix-paths`
command that switches SpinDoctor, and the settings files in the copy, to the copy. Undo
that run before you undo the copy.

A move to another drive copies each folder, checks the names, sizes, and dates of
the copied files, and only then deletes the old one. `--verify`, which compares
their contents, is for `--keep-source` only. If the copying fails, the old folder is
untouched. Files that
can't be deleted, usually because a program has them open, don't stop the move:
it ends by naming them, and you can delete that old folder yourself.

A move changes the paths in other programs' settings too, before it deletes the old
folder: emulator programs, ROM folders, and PC games in RocketLauncher's settings and
modules, and the paths in HyperSpin's and LEDBlinky's settings. A path that starts with
`..\` changes only when the move breaks it, for example because the new folder has another
name. The preview lists the files (every line with `--verbose`), the paths that stay as
they are, and what stays behind: backups, other folders in the settings, components you
left out, and ROMs or PC games in folders of their own. The files as they were go to an
`old-paths-<date>` folder in the backup folder. A file that can't be changed, because a
program has it open, doesn't stop the move: it ends by naming the file and the
`fix-paths` command for it. When a move stops halfway, the paths follow the folders that
did move. Undo puts the old paths back.

`--no-update-config` leaves only SpinDoctor's own settings on the old folders.

A move also names the links (symbolic links and junctions) in the moved folders that
still lead to the old one: delete those and make them again.

![The Migration page](screenshots/15-migration.png)

**New PC:** create a backup, configure destination paths there, then preview
`backup restore --use-current-paths`. Include settings deliberately, since they
contain credentials; folders you configured there stay as they are. A SpinDoctor snapshot is not a Windows image.

**Already moved by hand, or the drive letter changed:** change the old folder, or the
whole drive, to the new one (GUI: **Migration → Fix paths**):

```text
spindoctor fix-paths --from D:\Arcade --to E:\NewCab
spindoctor fix-paths --from D: --to E: --apply
spindoctor fix-paths --undo latest
```

It changes SpinDoctor's settings; HyperSpin's `Settings\*.ini`, `Menu\*\Settings.ini`,
and Startup Script; RocketLauncher's `Settings` and module INIs, with PCLauncher's games;
and LEDBlinky's `Settings.ini`. Nothing else in a file changes, and no files move. Only
whole folder names count, in any case and with either slash: `D:\Arcade` doesn't match
`D:\Arcade2`. Repeat `--from` and `--to` in pairs for several folders. The preview lists
every line, and what it leaves alone: paths that start with `..\`, which stay right while
the folders keep their places beside each other (it says which lead to nothing), other
folders, and a drive letter on its own, which can be a disc drive. Each file is backed up
first. A path you changed again since stays when you undo.

To give a PCLauncher system a folder by its name instead, use `repath-system --help`,
also for games with their own INI. The new folder has to be there. It leaves a `Rom_Path` that
names the wheel's PCLauncher INIs (`Modules\PCLauncher\<system>`), or another ROM
folder that didn't move, as it is, and backs up the RocketLauncher settings it
changes. Emulator-internal paths
(RetroArch, Dolphin, ScummVM, framefiles, virtual drives) are not universally
rewritten. Regenerate helper scripts and scheduled tasks after moving the EXE.

## Managing PC games

```text
spindoctor add-pc-system "PC Games" --no-menu --no-system-media --no-game-media
spindoctor pc-rename "PC Games"
spindoctor pc-fix-exe "PC Games" "Sample Game" --list-candidates
spindoctor pc-set "PC Games" "Sample Game" --set "ExitMethod=Process Close Application"
spindoctor game remove --system "PC Games" "Sample Game" --remove-pclauncher
```

`add-pc-system` adds games found in new folders. It lists the games whose program
is gone and leaves them on the wheel; `--remove-missing` takes them off and deletes
their launcher INIs, after a backup. It never counts a game as gone that
RocketLauncher can start: source port mods,
games set up in the wheel's shared `Modules\PCLauncher\<System>.ini`, Steam and
Origin games, links (`steam://…`, `com.epicgames.launcher://…`, `shell:…`), and
programs given relative to the RocketLauncher folder or to the game's
`WorkingFolder`. Check the program it picked for each new game in the preview;
`pc-fix-exe` changes it. It refuses a system that holds ROMs or is set up for them.
`pc-rename` writes launcher INIs only, not wheel XML. With
`--overwrite-pclauncher` it also corrects those whose program is gone.
`doctor` (PC games) judges them the same way.
In an INI that is there already, `--overwrite-pclauncher` (both commands) and
`pc-fix-exe` change only `Application` and `WorkingFolder`, after a backup.
`pc-fix-exe` is for games RocketLauncher starts with PCLauncher: it refuses any other.
Removing a wheel entry does not uninstall/delete the game. `--remove-pclauncher`
also deletes its launcher INI, after a backup. `game remove` and `ignore add` take
several names at once; a name that isn't on the wheel stops the removal of all of them.
`pc-set` changes single PCLauncher keys (`Parameters`, `ExitMethod`,
`AppWaitExe`, `FadeTitle` …) in a game's section and leaves the rest of its
INI as it is.

**One engine, many games** (Doom source ports, DOSBox, ScummVM): every game
starts the same program, and only its arguments say which game. One CSV sets
them all:

```text
game,Application,Parameters,ExitMethod
Doom II,C:\Ports\Engine\engine.exe,-iwad DOOM2.WAD,Process Close Application
Final Doom,C:\Ports\Engine\engine.exe,-iwad TNT.WAD,Process Close Application
Heretic,,-iwad HERETIC.WAD,
```

```text
spindoctor pc-set Doom --from-csv doom.csv
spindoctor pc-set Doom --from-csv doom.csv --apply
```

The first line names the `game` column and the PCLauncher keys. An empty cell
leaves that key as it is; on the command line `--set KEY=` takes a key out.
Setting `Application` also sets `WorkingFolder` to the program's folder. When
holding Esc doesn't close the engine, set an `ExitMethod`:
`Process Close Application` ends the program RocketLauncher started, before it
saves its settings: set them in its settings file
([Doom source ports](pc-games.md#doom-source-ports-settings-lost-to-a-forced-close)).
`--output-dir` writes the changed INIs to another folder instead, to check first.

Old games that need Windows' compatibility settings, vertical games that turn the
screen, and N64 ports: [PC games](pc-games.md).

## Renaming a game

```text
spindoctor rename --system NES --game "Old Name" --to "New Name"
spindoctor rename --system NES --game "Old Name" --to "New Name" --apply
spindoctor rename --undo <manifest>
```

The game keeps its place in the wheel. These take the new name with it, and get
the old one back with `--undo`:

- its ROM, also in a subfolder or in a folder named after the game, and the disc
  sheets and playlists that name it. When the ROM can't be renamed, the command says
  why and ends with an error. In a folder of its own, a game's data files, such as
  those of a ScummVM or Daphne game, keep the names the game looks for;
- its HyperSpin media, and its RocketLauncher fade and bezel folders;
- its favorites, play statistics, and genre and sort lists. Close RocketLauncher first
  when the game has statistics, and rebuild Favorites, Recently Played, and Most
  Played afterward;
- its section in `Games.ini` and its module settings: its own INI, and its section in
  the wheel's or the module's INI.

Settings, a fade, or a bezel that the new name has already stay as they are, and so do
the game's own beside them. When another wheel uses the same ROM, the preview names
that wheel: rename the game there too. `--undo` leaves module settings that you
changed after the rename, and says so. If a rename stops halfway, it prints the
`--undo` command that puts everything back.

A PC game's install folder keeps its name, because its PCLauncher settings start the
game from there. Key profiles and RocketLauncher's other media (guides, manuals,
MultiGame) keep the old name: rename those yourself.

MAME finds a game by the name of its zip file, so it won't start one under another
name. To change only the title the wheel shows, edit its description instead.

Two names that differ only in capitals are the same name to HyperSpin and Windows:
`rename` refuses another game's name, and can correct the capitals of the game's own.

## Launch tests

```text
spindoctor test --system MAME --count 3
spindoctor test --system MAME --count 3 --with-hyperspin --apply
```

Windows tests launch through RocketLauncher, look for startup failures,
error windows/logs, hangs and black screens, save a screenshot, then close the
game. These heuristics do not prove that gameplay or controls work.
Leave the cabinet idle; screenshots can include the whole monitor.

Closing a game ends only programs tied to its launch: those RocketLauncher
started (through a script or a `.bat` too), those a game store such as Steam
started for it, and those PCLauncher's `Application` or `AppWaitExe` names. Any
other program that opened a window meanwhile is left running, and the report
names it ([details](troubleshooting.md#launch-tests)).

With `--with-hyperspin`, HyperSpin is opened first and its start-up judged,
and it is closed when the run ends (unless `--leave-hyperspin-open`). The run
leaves through HyperSpin's exit menu only when that menu just quits HyperSpin;
on a cabinet whose exit menu shuts the PC down, HyperSpin's window is closed
instead ([details](troubleshooting.md#launch-tests)).

A small dialog box the game shows as it starts, with no error word in its
title (an engine's version box that the game's starter answers a moment
later), gets `test_popup_grace` seconds (5) to go. If it goes and the game
keeps running, it doesn't count, and the report's details name it. A box still
up after that, or one that goes and takes the game with it, fails the game; so
do, at once, a small window with an error word in its title and a Windows crash
report. The reason quotes what a pop-up says after its title (`Pop-up window
appeared: 'ERROR' saying "Required game data file not found: …"`), read from
the box while it is up; a box the game draws itself gives its title only.

A screen that looks black when the game is judged is looked at
`test_black_rechecks` more times (3), `test_black_recheck_gap` seconds apart
(2), because a game between two scenes (a fade, a loading screen) is dark for
a moment. "Screen looked black" is reported only when every look was black;
otherwise the first lit look is the saved screenshot.

Default sampling is three games per system. PCLauncher, custom wheels and
configured skipped systems are excluded unless requested. Names given with
`--game` are all tested, as written or with `*`, `?`, and `[...]` patterns, and one
that can't be says why. Entries that aren't
games (SpinDoctor's Toolkit helpers, shut down / restart / exit entries) are
never launched, even when their wheel is named; nor are PCLauncher entries
whose program is an uninstaller, installer, runtime installer or crash handler
instead of the game (`pc-fix-exe` points them at the game). Options include
genre/game selection, several systems in one run (repeat `--system`), duration,
resume and re-testing failures. In the GUI,
**Launch games** runs the games **Show games** listed, and says how many there are
and how long they take before it starts.
`--resume` and `--only-failed` take the last run; `--run NAME` names an older one
from `test --list-runs`. The report and the GUI's **Results** say what to try for
each game that failed.
Reports are in `~/.spindoctor/tests/<run>/report.html`, with CSV/JSON and logs.

RocketLauncher statistics are backed up and restored after each game.
`--cleanup report` lists new files (default); `remove` backs up and removes
eligible new files, never pre-existing ones; `off` disables tracking.
HyperSpin's `Media` and `Databases` are never looked in: games don't write
there, and another program may add wheel media or lists during a run. Neither
are SpinDoctor's own settings, results, backup, temporary, and output folders.
**Stop after this game** lets the open game finish its test, then ends the run;
**Stop** closes the game at once. Either way the play statistics are put back,
and **Continue** (`spindoctor test --resume --apply`) tests the games left,
with the cleanup the run began with. A stop ends the last look for new files
early, and the report says so. After a crash/forced stop, press **Clean up now**
or run `spindoctor test --recover`; ranked-wheel rebuilds refuse unfinished runs.

A recovery can come days later, so it takes only the launch that was cut off
out of the play statistics, and keeps what was played since. When it can't tell
them apart (the same game was played again), it leaves the statistics alone and
says how to go back to those from before the test. A statistics file that a power
cut damaged is put back as it was before the test. A copy of them all from before
the recovery is in the run folder, in `stats-before-recovery`. New files are only
listed, also after a `remove` run. When it can't do its work (the run folder's
drive is unplugged), it says why, ends with an error, and can be run again.

![The Test games page](screenshots/12-test-games.png)

## Managing intro videos

Set `intro_randomizer_dir` to the pool folder and `intro_video_target` to the
file HyperSpin actually plays. Then:

```text
spindoctor introvideo list
spindoctor introvideo add D:\Downloads\Intro.mp4
spindoctor introvideo convert
spindoctor introvideo swap
spindoctor introvideo install-autorun
```

Repeat modifying commands with `--apply`. Remove/restore retires/re-enables
pool files without permanent deletion. A video never replaces another one: if
its name is taken, it is added, removed, or restored as `<name>_2`. Only videos
go in (`.mp4`, `.m4v`, `.mov`, `.flv`, `.avi`, `.wmv`, `.mkv`, and `.webm`). Swap overwrites the configured target
with a copy, and picks only videos HyperSpin can play: an FLV, or an MP4 with
H.264 video and AAC sound, judged by the file's contents, not its name. `list`
shows why it skips any other, such as an MKV renamed `.mp4`. The copy is made
beside the target first, so a swap cut short leaves the old intro whole. An
intro that isn't in the pool, such as the one HyperSpin came with, is first
copied to `Disabled\`; `restore` puts it in rotation. While HyperSpin is playing
the intro the file is in use, so swap says that it waits, and for how long at most.

Swap picks at random. To use one video, name it: `spindoctor introvideo swap
"Capcom Intro.mp4"`, or pick it on the GUI's Intro Video page and click
**Play this next**. It has to be enabled and one HyperSpin can play. It stays
until the next swap: auto-run picks at random at every login, so turn it off
(`introvideo uninstall-autorun`, or **Turn off** under **New intro after each
login**) to keep your choice. Swap says so when auto-run is on.
Auto-run waits for the intro HyperSpin is playing to end, then `--delay-minutes`
more (2 at first; enabling it again keeps the wait it has), before it loads.

`spindoctor introvideo convert` shows how each video HyperSpin can't play would
become `<name>.mp4`, and `--apply` converts them with ffmpeg (the GUI's
**Convert** button does the same; `introvideo convert NAME` takes only that one):

- An H.264 picture (8-bit 4:2:0) is copied as it is, so nothing is lost.
- Any other picture (AV1, VP9, HEVC, 10-bit) is re-encoded to H.264 at a
  quality that looks the same (x264 CRF 16, preset slow). It is fitted into
  HyperSpin's screen (`[Resolution]` in its `Settings.ini`, else 1920x1080) and
  never enlarged. `--max-size keep` keeps its size.
- AAC sound is copied; any other becomes AAC at 256 kb/s.
- Cover art, subtitles and chapters are left out.
- Of two videos that would get the same name (`Song.avi` and `Song.mkv`), the
  second becomes `Song_2.mp4`.

A converted file must read as one HyperSpin plays and be as long as the
original, or nothing changes. The original then moves to `Disabled\`, never
deleted (`restore` puts it back). Re-encoding takes a while and uses most of the
processor, so convert when nobody is playing. You can stop it at any time: that
ends ffmpeg and removes the partial file, a finished video stays converted, and
the next run does the rest.

Videos downloaded from YouTube are usually AV1 or VP9 with Opus sound. yt-dlp
can fetch H.264 with AAC sound instead, which needs no conversion:
`yt-dlp -f "bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]" --merge-output-format mp4 <url>`.
Logon autorun and wheel refresh are separate scheduled tasks. After you move or
upgrade the EXE, open SpinDoctor once: a task whose EXE is gone then runs this
one, with the wait it had. Click **Update** when its line says it was set up by
an older SpinDoctor, as for a task from 5.0.0 or earlier, which doesn't wait for the intro
to end.

The consoles' own start-up logos, which emulators play before a game, are a
separate setting in each emulator: `boot-intros` turns them on or off
([start-up logos](start-up-logos.md)).

## Recovery from mistakes

Close affected cabinet software first. Sidecar backups and manifests are
command-specific, not universal guarantees.

| Operation | Recovery |
|---|---|
| XML/INI edits with a `.bak` | `backup sidecar list` shows every copy, newest first, and the file it is of; `backup sidecar restore FILE --from COPY --apply` puts one back (GUI: **Backup & Restore → Undo one change**) |
| Migration | `migrate --undo latest`, or a manifest's path or file name from `migrate --list-manifests` |
| Fixed paths | `fix-paths --undo latest`, or a file name from `migrate --list-manifests`; the files as they were: `scrub-restore <old-paths-folder>` |
| Curation archive | `curate --undo` (the last archive run, every system it covered; with `--system`, only that system's last one; with `--manifest FILE`, that one) |
| Black, unplayable or silent video fix | `check-videos --undo --apply` (the originals of the last fix) |
| Media import | `media-scan --undo` (the last import), or `media-scan --undo --manifest <manifest>` |
| Generated media | `generate-media undo --apply` (the last batch put in); `undo --system WHEEL --game GAME --apply` (only those games' files, from any put-in) |
| Batch edit / rename / clone | Owning command's `--undo <manifest>`. What you changed since stays and is listed: a field, a clone's media, or the whole clone when its ROM, disc sheet, or launcher file changed |
| Misplaced / restructure | Owning command's undo; manifests live in the ROM tree. `find-misplaced --undo --manifest <manifest>` and `organize SYSTEM --undo --manifest <manifest>` take an older one |
| Theme swap | `theme-apply --undo latest` (the newest run with something to undo) or a manifest path |
| Play-time repair | `play-times --undo --apply` (the last repair), or `play-times --undo --manifest <record> --apply`. A file changed since stays as it is and is listed |
| Scrub | `scrub-restore` using its backup, made by `--backup-dir` (a preview makes none) |
| `fav clear`, `recent clear`, `stats-report clear-wheel` | `scrub-restore` with the folder they name: a `scrub-<timestamp>` one in `backup_dir`, or in `~/.spindoctor/backups` when that isn't set. None is made with `backup_before_modify` off |
| Backup snapshot | `backup restore`, inspect first |
| Permanent delete / discarded recovery data | Independent backup only |

Use `--help` before undo: argument forms and gates differ. Undo restores
files right away, without `--apply`; only `check-videos`, `generate-media undo`,
`play-times`, and `undo` show a preview first.

`spindoctor undo` lists every change with a record, newest first, and undoes any of them by
its name: `spindoctor undo <record>` shows what comes back, and `--apply` does it. With
`--system` only that system's part of a theme swap or a curation is undone. In the GUI, open
**History**, choose **Can be undone**, pick the change, and press **Undo…**. With
**Apply changes** off that is a preview too.

Undoing a media import or a theme swap leaves files you changed or replaced since
alone, says so, and puts copies of their originals in a `.kept` folder next to the
manifest. Those files, and what stays of a clone, remain in the record, so the same
undo works later. When a newer run replaced a file, undo that run first: the message
names it.
A theme swap can be undone even when it was stopped halfway.
An undo that can't put everything back lists what is left and ends with an
error. After a migration, the settings then follow only the folders that did
go back; settings you changed since the migration keep their new values. A move
that stopped halfway can be undone too, unless a file differs between the old and
the new folder: then both are kept, and the error names one. When the drive or the
target folder can't be found, undo changes nothing and keeps its record, so you can
try again. When only one of the moved folders is gone, undo puts the others back and
names that one.

Handled Ctrl+C can preserve partial progress; GUI termination, crashes and
power loss may bypass cleanup. Atomic replacement protects individual files,
not an entire operation. Keep failed manifests and unfinished test journals
until recovery is complete. [Storage map](spindoctor-files.md).
