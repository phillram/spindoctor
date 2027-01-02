# Wheel refreshers and cabinet helpers

The GUI's **Custom Wheels** page manages refreshers, installation and startup
scheduling. All tools share `.spindoctor/config.json`.

## Wheel builders

| Main CLI | Pip helper |
|---|---|
| `spindoctor fav` | `spindoctor-fav` |
| `spindoctor recent` | `spindoctor-recent` |
| `spindoctor stats-report` | `spindoctor-stats` |

```text
spindoctor-fav rebuild --apply
spindoctor-recent rebuild --limit 20 --apply
spindoctor-stats build-wheel --limit 25 --apply
```

Favorites sorts by display title and imports HyperSpin favorites during rebuild.
`spindoctor-fav add` / `remove` take the same `--wheel own|favorites|both` as
`spindoctor fav add` / `remove` (add: the game's own wheel by default), and
preview until `--apply`.
Recent sorts by last played; Most Played ranks total time with play count as a
tiebreaker. Recent/Most Played read RocketLauncher statistics. Play counts are
real plays: RocketLauncher saves them two low (-1 after one play), so 2 is
added to those read from `Data\Statistics`.

HyperSpin sorts a game wheel by title, whatever the order in its database, so
titles in these two wheels start with their place (`01. `, `02. `).

With `--apply` and `ledblinky_dir` set, each rebuild also copies every game's
LEDBlinky profile to the wheel, as the main CLI commands do: LEDBlinky looks a
game up under the wheel it was started from
([LEDBlinky troubleshooting](troubleshooting.md#ledblinky)).

Current Windows releases ship no separate helper EXEs. Either standalone EXE embeds them:

```text
spindoctor-cli.exe --run-tool spindoctor-fav rebuild --apply
```

A `.bat` invoking the windowed GUI must wait:

```bat
start "" /B /WAIT "C:\SpinDoctor\spindoctor.exe" --run-tool spindoctor-fav rebuild --apply
```

### One RocketLauncher per game

A game on these wheels starts as if from its own wheel: the rebuild gives it a
`System=` section in `RocketLauncher\Settings\<Wheel>\Games.ini`, and
RocketLauncher then uses that system's emulator, settings, key profile, User
Functions and statistics ([how `System=` works](combined-wheels.md#with-system)).
The game's `Emulator=` in its own wheel's `Games.ini` is copied, since
RocketLauncher doesn't read that file after the switch. Rebuild after changing it.

These games still start through PCLauncher and a second RocketLauncher:

- games renamed on the wheel because two systems share the name;
- names with `]`, `=` or letters outside plain ASCII, which RocketLauncher may
  not find in the file;
- games whose system has no `Default_Emulator` in its `Emulators.ini`.

The rebuild says how many games start each way. SpinDoctor rewrites only the part
between its two marker comments. Your own sections outside them stay and win, so
to keep one game on two launches add its section there with a blank `System=`:

```ini
[Example Game]
System=
```

## Wiring into HyperSpin Tools menu

```text
spindoctor install-tools --tool refresh-all --apply
spindoctor install-tools --tool refresh-all --add-to-system Toolkit --apply
spindoctor uninstall-tools --tool refresh-all --add-to-system Toolkit --apply
```

Select helpers explicitly with repeated/comma-separated `--tool`. Other installed
helpers remain untouched. Without `--add-to-system`, files default to
`<rocketlauncher_dir>/Modules/HyperLaunch/Tools/spindoctor`; register their bats
in HyperHQ's Tools menu. `--output-dir` overrides the destination.

For a wheel, the target database must exist and use PCLauncher. Installation
uses its first `Rom_Path` when available, otherwise its PCLauncher folder, and
adds database/module routing and, with `--apply`, the bundled wheel art and video
of each entry that has none. A wheel named Toolkit also gets a main menu video,
unless it has one.
**Without `--apply` a wheel install only previews and writes nothing**, the
`.bat` files included (3.12.0 and older wrote them anyway; `doctor` points out
any left with no wheel entry). The same goes for the Tools menu, `idle-tour`
and `hyperspin-watchdog`.
A `.bat`, its `.ini`, or a wheel entry with a helper's name that doesn't run a
SpinDoctor command is somebody else's: install stops before writing anything,
and names it, and uninstall leaves it in place. Rename it to use the helper.
Existing custom art, videos and stills are preserved; uninstall only removes files
still matching SpinDoctor's bytes, and the main menu video with the last helper.

In the GUI it's **Custom Wheels → Cabinet tools for HyperSpin**. Each tool is
listed with what it does and where it is installed (refreshed after each
install or uninstall, or with **Check status**):

- **Wheel entries**: pick the wheel (Toolkit, if you have one), check the tools and
  click **Install into Toolkit wheel** or **Uninstall from Toolkit wheel**;
  the buttons name the wheel picked and follow **Apply changes** (off: a
  preview). **Or for HyperHQ's Tools menu** writes the same tools as `.bat`
  files to a folder instead; a folder of your own is remembered, and
  `uninstall-tools` looks there too.
- **Start with HyperSpin**: `idle-tour` and `hyperspin-watchdog`, with
  **Add to HyperSpin's startup** and **Remove from HyperSpin's startup**.

![Cabinet tools for HyperSpin, with the Toolkit wheel picked and nothing installed yet](screenshots/07-custom-wheels-cabinet-tools.png)

Helpers run through the EXE that wrote them. If you move or rename it, open
SpinDoctor once from its new place: the helpers then run it from there. The GUI
and CLI save where they are in `.spindoctor\spindoctor-path.txt` when they
start, and a helper looks there only when its own EXE is gone. Until then it
says to open SpinDoctor once; `idle-tour` and `hyperspin-watchdog` have no
window, so they just don't start. Helpers installed by 3.12.0 or older need
installing once more to get this. The cabinet helpers below
(`shut-down-cabinet` to `set-windows-resolution`) start their command and
return, and from `spindoctor-cli.exe` that start would open a console window
in front of HyperSpin. So when `spindoctor-cli.exe` writes them and
`spindoctor.exe` is in the same folder, they run `spindoctor.exe`, which has
no window. RocketLauncher still shows the `.bat`'s own console while it
starts the command: PCLauncher keeps track of a `.bat` by that window, and
with `HideConsole=true` and no `AppWaitExe` it stops with an error instead.

## Available helpers

| `--tool` | Runs |
|---|---|
| `refresh-favorites`, `refresh-recently-played`, `refresh-most-played` | Individual rebuild |
| `refresh-all` | All three rebuilds |
| `shut-down-cabinet`, `restart-cabinet` | Cancelable countdown, close frontend, shut down/restart Windows |
| `exit-to-windows` | Close frontend and restore desktop/taskbar |
| `restart-button-lights` | Clear PAC-LED64 onboard flash speeds and restart LEDBlinky, for buttons that keep blinking or are frozen on one color. Replaces the old `reset-button-lights` helper |
| `set-windows-resolution` | Restore primary display to HyperSpin's configured resolution |
| `idle-tour` | Start alongside HyperSpin, not from a wheel/menu |
| `hyperspin-watchdog` | Start alongside HyperSpin; restart it before its memory runs out ([details](hyperspin-watchdog.md)) |

Toolkit power/display/LED actions run **immediately**, not behind `--apply`.
Shutdown/restart force-close Windows applications after the countdown; save work.
Esc cancels the countdown. Exit To Windows restarts Explorer to restore the
taskbar. Resolution changes are saved. LED reset needs the compatible
`PacDrive32.dll`. Actions log to `.spindoctor/toolkit.log`.

## Wiring into Windows startup

In **Custom Wheels → Auto-refresh on cabinet startup**, enable the logon task,
or disable it; **Status** says which it is. It runs the number of minutes you set after
HyperSpin's intro video ends, or 10 minutes after login if HyperSpin hasn't started.
A task enabled in 5.0.0 or earlier counts from the login until you click **Enable auto-run** again. Generated BAT/VBS shims run embedded workers
hidden at low priority. Task Scheduler permissions depend on local policy.
The intro-video task is separate.

![Auto-refresh on cabinet startup: the delay, the status and the buttons for auto-run](screenshots/07-custom-wheels-auto-refresh.png)

After moving the EXE or upgrading from older releases, regenerate installed
helpers. Both tasks run the EXE by absolute path: opening the GUI points them
at itself when the EXE they ran is gone, and a task whose EXE is missing ends
quietly instead of showing "Windows cannot find". To move them to another copy
that still exists, re-enable them. `doctor` flags missing helper executables.
Installing the app alone schedules nothing.

The [idle tour](idle-tour.md) and the [HyperSpin watchdog](hyperspin-watchdog.md)
instead join HyperSpin's Startup Script list; they exit when HyperSpin closes
and must not have a broad EXE-kill Exit entry.

## Tools audit

```text
spindoctor tools-audit --extra-path D:\ArcadeUtilities --show-unknown
```

Inventories known utilities and suggests overlapping SpinDoctor commands.
It never uninstalls software. Drivers, mappers, HyperHQ, RocketLauncherUI and
gun software remain external dependencies where your cabinet uses them.
