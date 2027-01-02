# Idle tour

Windows-only `toolkit idle-tour` changes consoles while HyperSpin's own idle
mode spins games. Defaults: leave a console after five games or five minutes;
open a console after five main-menu selections or five minutes. Skipped wheels
count but are never opened. Items with no video advance after eight seconds,
and so do videos already shown in this console visit. Back on the main menu,
it steps off the console it just left at once, so that console's video doesn't
play a second time.

## What it needs

In HyperSpin `Settings/Settings.ini`:

- `[Main] Menu_Mode=multi`
- `[AttractMode] Active=true` (and preferably `Wait_For_Video=true`)
- `[LEDBlinky] Active=true`, so selection/spin calls appear in live `log.txt`
- A configured HyperSpin Startup Script as the Startup Program for auto-install

Close HyperSpin before editing settings; it writes them on exit.

## Installing it

```text
spindoctor install-tools --tool idle-tour --apply
spindoctor toolkit idle-tour --self-test
spindoctor doctor
```

The first command writes `Idle Tour.bat` and a missing `Idle Tour settings.ini`,
and adds it to the Startup Script's numbered `[Startup]` list after a backup.
Without `--apply` it only shows what it would do.
`--after-intro-minutes N` sets `StartAfterIntroMinutes`.
Existing settings survive reinstall. Number entries contiguously: the script
stops at the first gap, and installation refuses to reactivate hidden later
entries accidentally. `--add-to-system` is not supported for idle tour.

No `[Exit]` kill entry is needed: the tour exits with HyperSpin. Killing the
shared SpinDoctor EXE could also kill the GUI or another active helper.
Remove via `uninstall-tools --tool idle-tour --apply`.

## Settings

Section `[IdleTour]` in the helper's settings INI, read at tour startup:

| Key | Default | Meaning |
|---|---|---|
| `Enabled` | `1` | `0` disables |
| `StartAfterIntroMinutes` | `2` | Minutes after HyperSpin's intro video ends or is skipped before the tour loads, so it never makes the video stutter; `0` = as soon as it has |
| `GamesPerConsole` / `ConsoleMinutes` | `5` / `5` | First limit reached leaves a console; `0` disables that limit |
| `ConsolesOnMainMenu` / `MainMenuMinutes` | `5` / `5` | First limit reached opens an eligible console |
| `TourMaxMinutes` | `0` | Unlimited; set a limit to let Windows eventually blank the display |
| `Skip` | `Toolkit\|Favorites\|Most Played\|Recently Played` | Pipe-separated main-menu names; missing databases also skipped |
| `PauseWhile` | Empty | Pipe-separated EXE names that suspend key presses |
| `NoVideoSeconds` | `8` | Advance video-less items; `0` disables, otherwise at least 2 |
| `SkipRepeatVideos` | `1` | Advance a video already played since entering this wheel, after `RepeatSeconds`; `0` plays every video |
| `RepeatSeconds` | Empty | Seconds on a repeated video before its Down; empty = `NoVideoSeconds`, `0` plays repeats, otherwise at least 2 |
| `ReturnSpinMin` / `ReturnSpinMax` | `2` / `4` | Back on the main menu, step this many places off the console just left; `ReturnSpinMax=0` disables |
| `ReturnSpinMs` | `5000` | Every step of that must fit in this many ms from the main menu's return |
| `StallMinutes` | `6` | Safety net: press Down once after this many minutes with nothing moving; `0` disables |
| `KeyHoldMs` | `80` | Hold each synthetic key |
| `QuietMs` | `1500` | Quiet-log wait after idle-spin landing |
| `EndMarginMs` | `1500` | Change just before the video's end |

Edit supported counts/limits/skip settings through **Cabinet Tools → Idle Tour
settings** or `toolkit idle-tour-settings --help` (which also sets
`ReturnSpinMs`). **Save settings** and the command write at once; there is no
preview.
Other keys are edited in the INI. Restart the tour/HyperSpin to reload.

![Idle Tour settings, at their defaults](screenshots/08-cabinet-tools-idle-tour.png)

## Timing and safety

The tour reads HyperSpin's live wheel/LEDBlinky log events and MP4/FLV durations
(the `.flv` when a game has both, as HyperSpin plays it), honoring video-path
redirects. Unknown timing falls back to a quiet idle-spin landing. It reads
Start/Exit/Down/Up from `[P1 Controls]` and verifies transitions.

A repeated video is the very same file under another game's name (one clip
copied to many games, or a shared placeholder) or the same game landed on again.
Files match by size plus a hash of their first and last 64 KB, so different
videos of one size stay apart. A repeat no longer than `RepeatSeconds` (empty:
`NoVideoSeconds`) just plays. The list restarts with each wheel, so a shared
clip still plays once per visit; the tour log names the earlier game ("same
video as ...").

Exit puts HyperSpin back on the console it left, whose video would play again.
Right after the main menu returns, the tour presses Down (or Up) to a random
console 2–4 places away that it may open, in `Main Menu.xml` order minus
`enabled="False"` entries. It waits for each step's selection line, re-presses
a dropped key up to 3 times, and sends no new press in the last 800 ms of
`ReturnSpinMs`. The walk goes down and wraps round; it turns and walks up only
when skipped consoles fill its reach. If HyperSpin's order differs from the
file, it stops at the first console it may open; without the file it steps a
random count. If HyperSpin spins by itself meanwhile, that landing takes over.
The console it stops on is console 1 of the main menu.

A pause with nobody touching a control (a game run by another program, lost
focus, a popup, a `PauseWhile` program) keeps the wheel's count and its played
videos. Idle spins that land during the pause count, and an item's wait runs
from when it landed. Real input still starts the count again. The tour presses
nothing for 5 seconds after a pause, while HyperSpin catches up with having the
front window back.

HyperSpin sometimes takes a key late, after the tour has stopped waiting or has
pressed it again. When the wheel moves within 10 seconds of a Down or Up of the
tour's own that is still unanswered, the tour goes on from the item it moved to
("HyperSpin answered a key late" in the log). An item replaced within 3 seconds
that way isn't counted. Any other move without an idle spin is left alone: it may
be a pad Windows can't see.

A safety net keeps the tour from standing still on one item. HyperSpin doesn't
always spin by itself after a key sent by a program, so a key it dropped, or took
even later, could leave the wheel there until someone used a control. When nothing
has been logged and the tour has pressed nothing for `StallMinutes`, and the
video on screen is over, it presses Down once and carries on from there ("nothing
has moved in ..." in the log). Pauses don't count, and it never comes sooner than
a minute after HyperSpin's own idle `Time`. It stays off after a real control was
used, once the tour limit is reached, and with native joystick input enabled.
A settings file from before this key uses the default.

HyperSpin has a second, invisible window. When that one has the keyboard,
HyperSpin still counts as the front window and keeps spinning, but every key goes
nowhere. The tour checks before each key: it gives the keyboard back to
HyperSpin's main window, waits half a second and then presses ("HyperSpin's
keyboard was on ..." in the log). If that doesn't work it presses nothing and
says so once. When a wheel doesn't open or close after a key, the log names the
window that had the keyboard.

It sends no input during games, spins, popups, lost focus or detected real input.
Exit is sent only inside a console, and Up only on the main menu. With native
joystick input enabled, it uses landing-only transitions and sends no Down or
Up (so no step back on the main menu): Windows cannot see that joystick input
reliably enough to rule out an open exit menu.

The tour's keys count as input to **Windows**, keeping the display awake, but
do not reset HyperSpin's own idle timer. Set `TourMaxMinutes` if display sleep is
wanted. Human input resets the tour for the next idle session.

## Log and self-test

`toolkit idle-tour --self-test` reports settings, keys, log state, video lookup
and reasons not to act; it sends no keys. Tour events go to
`.spindoctor/toolkit.log`. Use this and `doctor` before changing safety timings.

When scripting HyperSpin yourself, hold keys long enough, send one at a time,
and confirm the log transition. Never blindly send Esc then Enter:
HyperSpin's exit menu is unlogged and can default to Yes.
