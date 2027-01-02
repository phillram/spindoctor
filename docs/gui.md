# GUI guide

Launch **`spindoctor.exe`** from a Windows GUI download, `spindoctor-gui` after
pip installation, or `python -m spindoctor.gui` from a checkout.
The binary embeds its workers; no separate CLI EXE is needed.

## Layout and safety

The sidebar groups **16 pages** and shares a **System** selector. Lists and tables
are read again after Setup is saved and after every command that isn't a preview,
and keep an order you haven't saved. Use the refresh button (↻) after changing
systems or games outside SpinDoctor. The bottom Output panel shows
commands, progress and errors; History retains this session's runs.
The mouse wheel scrolls the page, also over a dropdown or a number box.
The sidebar navigation scrolls independently, keeping Apply and System visible.
Above the selector, **(not used here)** marks the pages that do nothing with it.
Keyboard focus brings off-screen controls into view. Wide pages expose a
horizontal scrollbar when needed so controls remain reachable on small screens.
Output follows new messages while you are at the bottom; scroll up to read
without being pulled back down, then return to the bottom to resume following.

Pages also share the game you picked last for that system: pick one on Games, and
Custom Wheels and Maintenance start with it. Where no game means every game, such
as on Metadata & Media, **Use (game)** offers it instead, so a run never covers
less than the page says.

**Apply changes** starts off on every launch. It adds `--apply` to supported
actions, not a universal write lock: configuration, lists and helper-file
generation can save without it. Undo on most pages asks first and then acts,
even with it off. In Console it puts `--apply` in the line, or takes it out.
**Save order** on Main menu order, like the one for games, only shows the new
order while it is off. A system added to the menu since the table was loaded is
kept, at the end.
Read warnings before scheduling or invoking live cabinet actions.
See [command safety](commands.md#safety).

On Maintenance, select the blank System option for global ignores or all-system
match-cache operations. Game names in the ignore form can also be typed.

**View** controls verbose output, saved logs, help text, dark mode, Output
visibility and UI scale (0.6–2.0). Logs save to `output_dir` when enabled.
Window size, scale and last page are remembered; a new installation opens Setup.
Closing the window asks first when Setup fields or an order aren't saved, or when
something is still running. Closing stops a running command.
One GUI instance per user is allowed by default.

## First start

Until one of the four main folders is saved, SpinDoctor opens on **Setup** and says
what to do: choose the four folders, then click **Save**. There is no separate
setup window.

## Pages

Screenshots show the actual current GUI with synthetic data, dark theme and
125% UI scale. They contain no real cabinet inventory or scraper credentials.
Long pages scroll: a page's screenshot shows its top, and boxes further down have
their own here or in the guide for that task. **View → Show help text** is off in
them, as on a new installation; it adds an explanation to most boxes.

### Setup

Set the HyperSpin, RocketLauncher, ROMs, and Emulators folders. Beside each one the
page says whether it was found, also while you type. Right-click a box to open its
folder. Dragging a folder onto a box requires the optional GUI dependency.
Three parts are folded away. The first two open by themselves when something in
them needs a look:

- **More folders:** LEDBlinky, MAME, backups, the intro videos, saved logs, audit
  reports, and temporary files.
- **Download accounts:** ScreenScraper and TheGamesDB. **Test accounts** tries what
  you typed, before you save it. **Show passwords** shows all three.
- **All other settings:** every other setting `config set` can change, with its value
  and what it does. Select one, change it, and click **Save this setting**. This
  saves at once, also with Apply changes off.

**Save** writes only the fields you changed, so paths a migration updated stay. It
then checks every folder and file, and names the ones that look wrong. **Run health
check** only checks.
Output, History, and saved logs show `***` in place of a password or key, also
when its option or setting is mistyped.

![Setup](screenshots/01-setup.png)

### Diagnostics

Cabinet inspection: preflight (`doctor`, tools inventory, full audit; the end of
Output says what they found), system audits, duplicates, misplaced/orphan files,
disc/archive checks, search, DAT verification (XML DATs, not ClrMamePro text files),
coverage, playtime and previews.
Reports and caches may be created. **Run health check** only checks, also with
**Apply changes** on: to repair what it can, run `doctor --apply` in Console.
**Restore RocketLauncher settings** and **Fix lost play times** do write with it on.
The scans only report: move misplaced games with
`find-misplaced --all --apply` in Console, and delete orphan media with
`find-orphan-media --all --apply` in a terminal, which asks first. A scan that
couldn't read a wheel's database, or a file, says how many it didn't check. A
**Report CSV** name without a folder is saved in `output_dir`.

![Diagnostics](screenshots/02-diagnostics.png)

### Systems

Reorder, sort, hide/show, add or remove main-menu systems; bootstrap console/PC
systems and set overrides. Blank a field and press **Save override** to remove that
override. **Where wheels start** sets first, last or random
game for selected/all wheels. Close HyperSpin before writing those settings.

![Systems](screenshots/03-systems.png)

![Where wheels start: each wheel with the game it starts on](screenshots/03-systems-wheel-start.png)

### Games

Reorder/remove database entries, rename/clone games, scan new PC installations
(PC systems only) and fix a PCLauncher's executable. Picking a game in the table also
picks it for **Rename game** and **Apply fix**. **Scan and add new games** removes no
game: [Managing PC games](workflows.md#managing-pc-games) and
[Renaming a game](workflows.md#renaming-a-game) say what each changes.

![Games](screenshots/04-games.png)

### Metadata & Media

Refresh metadata/artwork for one system, all systems or a saved subset; import
local media, sync databases, batch-edit metadata, fill theme zips and generate
configs. **Run full metadata refresh** adds new ROMs to the database first, then downloads
game info and media, so new games are looked up in the same run. Per-game overrides pin provider
IDs or Steam App IDs: pick a game to see its saved ones, and empty a box and save to
remove that ID. Ambiguous matches can be skipped rather than auto-picked, for
metadata and media downloads alike; the output then lists each one's closest matches
with their IDs. **Apply selected** downloads the picked Steam
media for the game that was scanned, or previews it with **Apply changes** off.
With a game picked, **Run bulk edit** changes only that game; with **All systems** on it
edits every system, and asks first. With **Set** blank it only lists the games that match. Theme fill, the folder
import, and **Update RocketLauncher INIs** always cover the whole system, so with a game
picked they ask first when **Apply changes** is on. So do the downloads when **Re-scrape
already-complete entries too** or **Overwrite existing files** is on. Replaced media is
not kept; the database's `.bak` file has the values it had.

![Metadata and Media](screenshots/05-metadata-media.png)

### Maintenance

Preview region/revision curation and veto individual retirements before applying.
A file you untick there is remembered, and **Archive or delete duplicates** and
the CLI leave it alone too, until you tick it again. The preview window follows
**Apply changes** like every other button. Archive supports undo; permanent
deletion does not. Also manage ignores and preview cache/manifest cleanup.
Cleanup asks before it deletes backups, undo records, or choices you made by hand.

![Maintenance](screenshots/06-maintenance.png)

### Custom Wheels

Import/manage favorites, refresh selected smart wheels, register them on the main
menu, install cabinet tools and schedule startup refreshes.
**Cabinet tools for HyperSpin** lists each tool with what it does and where it
is installed: **Wheel entries** go on the wheel picked there (Toolkit, if you
have one; the Install and Uninstall buttons name it) or in HyperHQ's Tools
menu, and **Start with HyperSpin** holds Idle Tour and HyperSpin Watchdog,
which HyperSpin's Startup Script starts. With **Apply changes** off the wheel
and startup buttons only preview ([details](standalone-tools.md#wiring-into-hyperspin-tools-menu)).
**Manage favorites → Add to** picks where Add puts a game: its own wheel's
HyperSpin favorites (the default), the Favorites wheel, or both. Remove takes
it off both.
The Idle Tour settings section controls limits, repeated videos, the step back
on the main menu, the safety net and skipped wheels.

![Custom Wheels](screenshots/07-custom-wheels.png)

![Cabinet tools for HyperSpin: wheel entries, the Tools menu folder and the tools that start with HyperSpin](screenshots/07-custom-wheels-cabinet-tools.png)

Further down: [Idle Tour settings](idle-tour.md#settings),
[Auto-refresh on cabinet startup](standalone-tools.md#wiring-into-windows-startup)
and [Reset wheel data](workflows.md#daily-wheel-refresh).

### Intro Video

Manage the enabled pool, see how long each video is, add videos, retire/restore
selections, convert videos HyperSpin can't play, swap the current intro and register/remove its Windows-logon task. **Console start-up logos** lists
the emulators whose console start-up logo can be turned on or off now, with each
logo's current state, and switches the selected rows or all of them
([start-up logos](start-up-logos.md)). One that can't turn it on yet is named below
the list, with the reason.

![Intro Video](screenshots/08-intro-video.png)

### LEDBlinky

Set up controls, generate/audit/prune profiles, adjust colors and brightness,
manage lighting behavior, and back up or restore the LEDBlinky folder.
**LED animations (.lwax)** makes animations
(cute themes and your own colorways of them, fades, a button map test, the
pattern library) and rates any animation for flashing. New animations need
signing in LEDBlinky's Animation Editor: see [LED animations](led-animations.md).

With **Apply changes** on, **Make them one color**, **Randomize colors**, and a
fill that overrides games of one color ask first, and say how many games change
or lose their own colors. Brightness 100% is your own colors, as they were
before you dimmed them. **Restore from** starts with the newest backup that has
LEDBlinky's files.

Run full setup before **Fill default colors**: the fill gives MAME games without
an entry plain colors, and setup then skips them. LEDBlinky reads those colors
only for wheels with MAME in the name; for every other wheel,
`ledblinky profiles` sets up the lights.

![LEDBlinky](screenshots/09-ledblinky.png)

### Lightgun

Find Sinden's software and DemulShooter, audit hooks and User Functions, and
add launch hooks that start DemulShooter. Target and Extra args clear when the system
changes. **Configure system** asks before it replaces a command RocketLauncher
already runs for that system. See [light-gun limitations](lightgun.md).

![Lightgun](screenshots/10-lightgun.png)

### Test games

Choose system(s), genre, names or a random count; preview with **Show games**.
With Apply on, **Launch games** says how many games that is and how long they
take, then runs those same games through RocketLauncher.
Options include opening HyperSpin first and reporting/removing newly created
files. View failures, screenshots and the HTML report; resume, re-test or recover
an interrupted run. Leave the cabinet alone while tests run.

![Test games](screenshots/11-test-games.png)

### Generate Media

Show what a wheel is missing; draw wheel pictures, record videos or screenshots
from the games, make "No video found" placeholders, and make RocketLauncher
launch screens from each game's own picture (or one you pick); then look at the batch,
put it in, or undo the last one (**Undo these games**: only the games typed in
Game names, from any put-in). With Apply on, **Record games** asks first and
takes over the screen. Works without internet.
[Guide](generate-media.md).

![Generate Media](screenshots/12-generate-media.png)

### Backup & Restore

**Make a backup** copies **Settings and game lists**, which is small, **Everything**,
or the parts you choose, with the size of each. Counting a large library takes a
while. With Apply changes off, **Back up now** only shows what it would copy.

**Your backups** lists what is in the backup folder, and marks a backup that is
incomplete, not finished, damaged, or not checked (made by an older version).
**Open a backup elsewhere…** adds one from another folder. **See what changed**
compares a backup with what is there now. **Restore…** shows the parts in the
backup, what each one replaces, and where it goes. When folders have moved since
the backup, it says so and uses the new ones, unless you choose the old. Favorites
and other SpinDoctor files that are newer than the backup's stay, unless you untick
that. With Apply changes on, a question names each part once more, how many files it
replaces, how many it keeps because the backup doesn't have them, and the parts that
won't be restored. After a restore to other folders, the end names the HyperSpin and
RocketLauncher files that still hold the old paths.

**Undo one change** lists the copies SpinDoctor makes before it changes a file, what
a reset of favorites or play statistics deleted, and backups of LEDBlinky alone.
**Put this copy back** first saves what is there now.
[Guide](workflows.md#backup--restore).

![Backup and Restore](screenshots/13-backup-restore.png)

### Migration

First choose the job:

- **Move or copy my library.** Tick the folders, each shown with where it is now, and
  fill in the new one. "HyperSpin" is the whole folder here; on Backup & Restore it is
  two parts, menus and media. Folders inside HyperSpin move with it. **Preview move**
  lists the folders, every settings file whose paths change, the paths that stay as they
  are, and what stays behind, such as backups. With **Apply changes** on, the button reads
  **Move now** and asks first. A move also changes the paths of emulators, ROMs, and PC
  games in the settings of RocketLauncher, HyperSpin, and LEDBlinky, after a backup.
  A copy changes nothing else, and its output has the command that switches everything to
  it. **More options** has the folder names, and for a copy a check of every file and a
  list of systems: a move always takes the whole games folder.
- **Fix paths: I moved it, or a drive letter changed.** Changes one old folder, or a whole
  drive such as `D:`, to the new one in the settings of SpinDoctor, HyperSpin,
  RocketLauncher, and LEDBlinky. It moves no files. **Preview paths** lists every file,
  line, and old and new path, and what it leaves alone and why. **Update RocketLauncher
  INIs**, also here, gives RocketLauncher each system's games folder from SpinDoctor's settings.

**Undo** lists the moves, copies, and path fixes, newest first, and names the run before it
starts. The emulators' own settings still need checking by hand.
[Guide](workflows.md#migration).

![Migration](screenshots/14-migration.png)

### History

Review session commands, their output, and how they ended: **done**, **preview**,
**found problems** (a check that found something), **stopped** (by you), or
**failed**. Errors and previews of the window itself are listed too. Of a very long run
only the start and the end are shown, and a saved log has all of it. For durable recovery
records use **File → View logs & manifests**, not session History. A folder restructure
isn't in that list: undo it with `organize --system NAME --undo`.

![History](screenshots/15-history.png)

### Console

Do anything SpinDoctor can do, including what has no button. The list has every
command with what it does. Type words from the name or the description under
**Find**: `favorites` finds `fav add`. Picking a command fills the line, puts in
the system from the sidebar, and selects the first value still to fill in, such as
`<ROM>`. Enter goes to the next one, and runs the line when none is left. A line
you typed or changed yourself isn't lost when you pick another command:
**Put my line back** returns it.

The text above **Run** says what will happen: only a report, a preview, a
change, or a delete that can't be undone. When SpinDoctor isn't sure, it says that
the command may change files. Only what you see in the line is run. **Apply
changes** in the sidebar puts `--apply` in the line, or takes it out, for commands
that have it. You can also type it yourself, and it stays until you next use the
switch.

**Show options** shows what the command does and everything it takes.
**Ready-made lines** has common mixes of options for the command in the line.

You can also type or paste a command, with or without the `spindoctor` in front,
one at a time. A command with a placeholder left in it (`<SYSTEM>`), or half of
one (`MAME>`), is refused. Put quotes around a value with spaces
(`--set genre="Beat 'em up"`, `"D:\My Games\"`); they never become part of it,
and a backslash is always just a backslash. A command that deletes for good, such
as `curate --action delete --apply --yes`, or replaces media without keeping it,
such as `fetch-media --overwrite --apply`, asks first. **Stop** ends
`test --apply` and `generate-media record --apply` as on their own pages: the
game is closed and its play statistics are put back.

![Console](screenshots/16-console.png)

## Menus, shortcuts and stopping

**File** opens configuration/library folders, logs/manifests and theme tools.
**Help** offers setup, release checks and About. The GUI checks GitHub for new
releases; disable with `SPINDOCTOR_NO_UPDATE_CHECK=1`.

- `Ctrl+1`…`Ctrl+9`: first nine pages.
- `Ctrl+F`: find in Output; `Ctrl+backtick`: toggle Output.
- `Ctrl++`, `Ctrl+-`, `Ctrl+0`: adjust/reset UI scale.
- Right-click text fields/output for editing/copy actions.

**Stop** can terminate an ordinary worker before its cleanup completes.
For launch tests and recordings it first requests orderly closure and statistics restoration;
**Stop after this game** lets the open game finish its test or recording first. If interrupted, use **Recover now** or
`spindoctor test --recover` before rebuilding ranked wheels.

## Refreshing screenshots

On Windows 10+, from a source checkout with Python 3.10+ and Pillow 11.2.1+:

```text
python scripts/capture_gui_screenshots.py
```

The script isolates HOME/configuration in a temporary synthetic cabinet, disables
update/task probes, runs only a sample `systems` command, and captures the app
window rather than the desktop. Replace all page images together and remove
obsolete filenames when pages change. Never capture a real cabinet for these docs.

The images come out the same on any screen: the app is drawn as on a display at
150% scaling, in a window that may be larger than the screen, which the script
moves around and captures in parts. Leave the PC alone for the minute it takes.
`SECTIONS` in the script lists the boxes that get an image of their own.
`--page "Custom Wheels" --output <folder>` captures only that page, to try a
change out.
