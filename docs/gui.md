# GUI guide

Launch **`spindoctor.exe`** from a Windows GUI download, `spindoctor-gui` after
pip installation, or `python -m spindoctor.gui` from a checkout.
The binary embeds its workers; no separate CLI EXE is needed.

## Layout and safety

The sidebar groups **17 pages** and shares a **System** selector. Lists and tables
are read again after Setup is saved and after every command that isn't a preview,
and keep an order you haven't saved. Use the refresh button (↻) after changing
systems or games outside SpinDoctor. The bottom Output panel shows
commands, progress and errors; History keeps the last 200 runs, also after you close the app.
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
**Save changes** on Systems and **Save order** on Games only show what would change
while it is off. A system added to the menu since the list was read is kept, at the
end.
Read warnings before scheduling or invoking live cabinet actions.
See [command safety](commands.md#safety).

**View** controls verbose output, help text, dark mode, Output visibility and UI
scale (0.6–2.0). **File → Undo a change…** opens History with what can be undone.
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
then checks every folder and file, and names the ones that look wrong. **Check my
cabinet** only checks.
Output, History, and saved logs show `***` in place of a password or key, also
when its option or setting is mistyped.

![Setup](screenshots/01-setup.png)

### Diagnostics

Is the cabinet fine, are the games fine, and where is this game. Only the
**Repairs** box changes anything. The checks read only, also with **Apply changes** on.

- **Check my cabinet** looks at the folders, emulators, wheels, videos, and lights (`doctor`).
- **Check games** runs the checks you ticked, for the system in the sidebar or for **Every
  system**: missing games, info, and art; duplicate games; files in the wrong system; leftover
  art and videos; disc sets and playlists; videos HyperSpin can't play; and archives with no
  game inside. Duplicates across systems are looked for with **Every system** on. One check
  that fails doesn't stop the others. **Save as CSV…** runs the same checks and saves what
  they find, one file for each check.
- **Needs attention** then lists what was found, worst first. Pick a problem to read the page
  and the button that fix it, and press **Go to …** to open that page at that button. A
  fix that has no button names its command, which **Copy the command** copies. The whole
  report is in Output and in History. A scan that couldn't read a wheel's database, or a file,
  says how many it didn't check.
- **Look up a game** searches every system by part of a name, or shows every file of one game
  of the sidebar's system.
- **Repairs** each show what they would do while **Apply changes** is off. **Make safe repairs**
  adds what `doctor --apply` can add, without the rest of the check. **Fix videos** and **Move
  misplaced games** follow **Every system** above. Videos, play times, and moved games can be
  undone in History.
- **More** holds the check against a DAT file (XML DATs, not ClrMamePro text files), picture
  sheets of the wheels, totals, and the system's folders.

Leftover art and videos are deleted on **Maintenance**, which asks first.

![Diagnostics](screenshots/02-diagnostics.png)

### Systems

One list has the systems on the main menu, with their order, whether they are hidden,
and the game each wheel starts on, and below them the systems that aren't on the menu.
Pick one or more, then move, hide, take off the menu or put on it, or use **Start on**
for the first, the last, or a random game. What isn't saved yet is counted beside
**Save changes**, which writes the order, what is hidden, and where wheels start, after
one question that names them. Close HyperSpin first: where wheels start isn't changed
while it runs. **Undo changes** puts back what is saved. **Sort** works on the saved
menu, and **More** has the backups of the menu.

Picking one row also picks that system in the sidebar, and the parts below are about it:

- **Settings**: its emulator, ROM folder, file types, folder layout, numbers at
  ScreenScraper and TheGamesDB, names at LaunchBox and libretro, and the window title of
  its emulators. Blank a box and press **Save settings** to go back to the standard;
  **Clear all settings** does that for all of them. What you type for one system waits
  there while you look at another.
- **Folders and sort wheels**: move each game into its own folder and back, and build the
  wheels by genre, year, letter, and maker.
- **Console start-up logos**: which emulators show a console's own logo, for all systems
  ([start-up logos](start-up-logos.md)).

**New system** adds a system for ROMs or for PC games, and then lists the next steps.

![Systems](screenshots/03-systems.png)

### Games

Order, find, rename, clone, and remove the games of the sidebar's system. The game
picked in the list is the one everything below is about. A name you typed is cleared
when you pick another game, so it can't end up on the wrong one. **Rename** and
**Clone** take a new ROM name, a new title, or both. Ctrl or Shift picks several games:
they move together, and **Remove from wheel** names them and asks. Tick **Ignore** there
to keep a sync or scan from putting them back.

A system that starts PC games also shows what the picked game starts. **Change how it
starts** sets the program, its options, and how to close it. **Scan for new and missing
games** adds new ones, and takes off those whose program is gone only when you tick that
box: [Managing PC games](workflows.md#managing-pc-games) and
[Renaming a game](workflows.md#renaming-a-game) say what each changes.

![Games](screenshots/04-games.png)

### Metadata & Media

**Get what's missing** adds new ROMs to the database, then downloads game info and
media, for the system in the sidebar, the systems you choose, or all of them. To run
one part, uncheck the others. The line beside the button says what the next run
covers. Nothing you have is replaced. **Show what's missing** lists the games first.

**More options** can replace info or media, ask the sources again, and remove games
with no ROM from the database. Those count for one run with **Apply changes** on, which
asks first and says how many games or files it affects, and then they are off again.
Replaced media isn't kept; the database's `.bak` file has the values it had.

The other parts of the page fold open:

- **Fix one game**, for the game picked at the top: save its IDs, pick the right match
  when a run was unsure, or download its Steam media. **Saved IDs and choices** lists
  what is saved for the system. To look a game up again, remove its saved match.
- **Add media from this PC** takes a folder or one file. A folder import covers the
  whole system and can be limited to some kinds of media.
- **Edit info for many games** changes the games that match your conditions. Set
  nothing to only list them, save the list as CSV, or give each game its own values
  with **Use a CSV file**.
- **Themes** makes blank themes that play the video, for games without one. You can also
  look through HyperSpin's own art, and use or make a theme pack. Making a pack copies
  the art to a new folder, also with **Apply changes** off.
- **Databases and backups** shows how old the LaunchBox database is and updates it, and
  puts an earlier game list or RocketLauncher file back.

To update the ROM folders in RocketLauncher's settings, use Migration.

![Metadata and Media](screenshots/05-metadata-media.png)

### Maintenance

**Find extra copies** lists the games with several copies, such as one per region, and
which copy of each stays. **Change** sets the order of the regions, and whether the
newest or oldest version stays. With **Apply changes** on, **Archive checked files**
moves the files still checked to a `_retired` folder beside them. A file you uncheck is
remembered, and the CLI leaves it alone too, until you check it again. **Undo** names
the run it takes back, and **Earlier runs** can take back another one, or one system of
a run. To delete copies for good, use `curate --action delete` in Console.

**Ignored games** lists the games that checks and downloads leave out. You can type
the name of a game to add it.

**Free up space** deletes old files. **Check sizes** shows how much each line frees,
and **Choose** picks single kinds of files and how many of the newest to keep. **Backups
and undo records** includes the dated `.bak` files in your backup folder, but not full
backups. Without them, those earlier changes can't be undone. **Find leftover art and
videos** lists the media of games you no longer have and deletes what you leave checked.
Nothing brings that back. Both say how many files go, and ask first.

![Maintenance](screenshots/06-maintenance.png)

### Custom Wheels

The table shows Favorites, Recently Played, and Most Played: how many games each
has, when it was last refreshed, and whether it is on HyperSpin's main menu.
**Refresh checked** builds the checked ones again, and **Add checked to main menu**
puts them there. A wheel you take off the main menu stays off.
**At Windows login** refreshes all three by itself
([details](standalone-tools.md#wiring-into-windows-startup)).

**Favorites** lists the games on the Favorites wheel, and what the next refresh adds
or takes off: a game you no longer mark in HyperSpin leaves, and one whose game is
gone is kept in the list but left off the wheel
([how that works](workflows.md#favorites)). **Add** puts the picked game of the
sidebar's system on its own wheel's HyperSpin favorites (the default), on the
Favorites wheel, or on both. **Remove selected** takes the picked rows off both,
and asks first.

**Recently played games** lists what you played last. **Reset favorites or play
statistics** deletes them, or puts back what an earlier reset deleted
([details](workflows.md#daily-wheel-refresh)).

![Custom Wheels](screenshots/07-custom-wheels.png)

### Cabinet Tools

**Tools on a wheel** lists what you can start from HyperSpin itself, with what each
does and where it is installed. Pick a wheel (Toolkit, if you have one) or a folder
for HyperHQ's Tools menu, check the tools, and click **Install checked** or
**Uninstall checked**. **Beside HyperSpin** has Idle Tour and HyperSpin Watchdog,
which HyperSpin's Startup Script starts
([both](standalone-tools.md#wiring-into-hyperspin-tools-menu)).
**HyperSpin's memory** lets HyperSpin.exe use 4 GB instead of 2
([why](hyperspin-watchdog.md)). **Idle Tour settings** holds the limits, repeated
videos, the step back on the main menu, the safety net, and skipped wheels
([settings](idle-tour.md#settings)). **Save settings** writes at once; the other
buttons only preview with **Apply changes** off.

![Cabinet Tools](screenshots/08-cabinet-tools.png)

### Intro Video

The line at the top names the video HyperSpin plays next. The list shows how long
each video is and whether it is in rotation, disabled, or one HyperSpin can't play.
**Play this next** puts the picked video in place. With none picked the button says
**Play a random one next**: to pick none again, click the picked video a second time,
click below the list, or press Esc. **Disable** takes the picked videos out of
rotation and **Enable** brings them back; no file is deleted. **Convert** makes the
ones HyperSpin can't play into MP4s it can, all of them or only those picked.
**New intro after each login** puts a random video in place at every login
([managing intro videos](workflows.md#managing-intro-videos)).

Consoles' own [start-up logos](start-up-logos.md) are on [Systems](#systems).

![Intro Video](screenshots/09-intro-video.png)

### LEDBlinky

Change button colors and light animations. The page works on the sidebar's
system, or on one **Game** of it; **Every wheel** takes the whole cabinet.

- **Colors**: one color, or random ones for each game. **Now** shows what is set
  for the system or game you picked.
- **Exit, Pause, and Select in a game**: what those buttons do during a game.
  Search and the mouse buttons are in a fold below.
- **Animations**: what plays in the menus, as a screen saver, and on the buttons
  a game doesn't use. **Make or check an animation** makes new ones, and rates
  any animation for flashing: see [LED animations](led-animations.md).
- **Undo**: every automatic copy, with its time and the change it was made
  before, and your full backups of the LEDBlinky folder. Pick one, and
  **Put this copy back**. Copies from older versions show their time only.
- **Set up lights**: runs the setup steps in the right order, and stops at the
  first one that fails. **Run one step** runs one of them.
- **Color names and brightness**: what each color name is, and how bright the
  lights are. Brightness 100% is your own colors, as they were before you dimmed
  them.
- **Repairs**: checks for the Search menu, old color codes, entries for games in
  no wheel, one game's lights, and MAME games with no colors.

With **Apply changes** on, a change to every game of a system or of every wheel
asks first, and says how many games change. So do **Remove unused entries**,
**Put this copy back**, and a set up that replaces colors games have already.

Run **Set up lights** before **Fill in colors**: the fill gives MAME games
without an entry plain colors, and setup then skips them. LEDBlinky reads those
colors only for wheels with MAME in the name; for every other wheel, the button
profiles that **Set up lights** makes have the lights.

![LEDBlinky](screenshots/10-ledblinky.png)

### Lightgun

Find Sinden's software and DemulShooter, audit hooks and User Functions, and
add launch hooks that start DemulShooter. Target and Extra args clear when the system
changes. **Configure system** asks before it replaces a command RocketLauncher
already runs for that system. See [light-gun limitations](lightgun.md).

![Lightgun](screenshots/11-lightgun.png)

### Test games

Pick the sidebar's system, **All systems**, or **Pick several…**, then a genre
and a random number of games, every game, or games by name. **Show games** lists
them. With Apply on, **Launch games** says how many that is and how long they
take, then runs those same games through RocketLauncher. Leave the cabinet alone
while tests run; **Stop after this game** shows while they do.

**More options** has opening HyperSpin first (with its intro, and leaving it open
at the end), skipped systems, what happens to files the games create, and random
games only from some names.

**Results** lists every run, newest first. Pick one to see its games, and a game
to see why it failed and what to try. From there: **Test again**, **Test all
failed**, its screenshot and RocketLauncher log, the report, and the run's
folder. **Continue** shows beside a run that didn't finish, and **Clean up now**
at the top of the page after a run that was cut off.

![Test games](screenshots/12-test-games.png)

### Generate Media

Works without internet, in three steps:

1. **Which games**: the sidebar's system or **All systems**, and games by name if
   you want only some. **Show what's missing** counts them.
2. **What to make**: wheel pictures, videos, screenshots, a system's Main Menu
   logo or video, launch screens, or "No video found" placeholders. Only that
   kind's options show, with the rare ones under **More options**. With Apply on,
   recording asks first and takes over the screen. The title design and the
   recording settings are there again the next time you start SpinDoctor.
3. **Check and put in**: the list says what each batch holds, and whether it is
   in HyperSpin yet. **Look at it**, **Put in**, **Open folder**, and **Delete
   batch…** are for the one you pick, and **Put in all waiting** takes the rest.
   **Undo** takes out the last put-in, or only the games named in step 1.

[Guide](generate-media.md).

![Generate Media](screenshots/13-generate-media.png)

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

![Backup and Restore](screenshots/14-backup-restore.png)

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

![Migration](screenshots/15-migration.png)

### History

Every command SpinDoctor ran, newest first, with its output and how it ended: **done**,
**preview**, **found problems** (a check that found something), **stopped** (by you), or
**failed**. Errors and previews of the window itself are listed too. The last 200 runs stay on
this PC after you close the app, with passwords and keys hidden, and of a very long output only
the start and the end. **Save…** of a run of this session has all of it.
[What is stored](privacy.md).

**Can be undone** shows only the changes that left an undo record, also those made from the
Console, a terminal, or an older version: moves to a new drive, archived extra copies, info
edits, renames and clones, added and generated media, fixed videos, theme packs, play time
repairs, misplaced games, and folder layouts. Every layout change stays in the list, not only
the latest. Pick one to see what it changed, then press **Undo…**. With **Apply changes** off
that shows what would come back. With it on, it lists what comes back and asks first. For a
theme pack or archived copies of several systems you choose all of them or one.

Files you changed since stay as they are and are named. **More** shows the undo file, opens
SpinDoctor's folder, and clears the history. Clearing it deletes the runs, not the undo records.
If the history can't be written, a line under the list says so, and everything else works.

![History](screenshots/16-history.png)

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

![Console](screenshots/17-console.png)

## Menus, shortcuts and stopping

**File** opens the settings file and the main folders. **Undo a change…** shows what
History can undo.
**Help** offers setup, release checks and About. The GUI checks GitHub for new
releases; disable with `SPINDOCTOR_NO_UPDATE_CHECK=1`.

- `Ctrl+1`…`Ctrl+9`: first nine pages.
- `Ctrl+F`: find in Output; `Ctrl+backtick`: toggle Output.
- `Ctrl++`, `Ctrl+-`, `Ctrl+0`: adjust/reset UI scale.
- Right-click text fields/output for editing/copy actions.

**Stop** can terminate an ordinary worker before its cleanup completes.
For launch tests and recordings it first requests orderly closure and statistics restoration;
**Stop after this game** lets the open game finish its test or recording first. If interrupted, use **Clean up now** or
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
