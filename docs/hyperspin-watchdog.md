# HyperSpin watchdog

HyperSpin 1.5 is a 32-bit program, and its built-in Flash player draws every
screen. Each wheel, theme and video leaves a little memory behind. After hours
of idle mode, Flash can't get more: the screen turns white with a gray circle
and a white "!", and no control gets past it. HyperSpin still counts as
"responding", so nothing else notices. Only starting HyperSpin again gives the
memory back. Going in and out of wheels or games doesn't, because HyperSpin
keeps running while a game plays.

There are two Windows-only tools for this:

- `toolkit hyperspin-4gb` raises HyperSpin's limit from 2 GB to 4 GB, so it
  lasts about twice as long.
- `toolkit hyperspin-watchdog` restarts HyperSpin at a quiet moment before the
  limit is reached.

## Raising the limit to 4 GB

```text
spindoctor toolkit hyperspin-4gb
spindoctor toolkit hyperspin-4gb --apply
```

64-bit Windows gives a 32-bit program 2 GB of address space unless its EXE
says it can use more. That is one bit in the header, "large address aware";
with it set, the program gets 4 GB. Apply sets only that bit, after backing up
`HyperSpin.exe` (as `HyperSpin.<date>.bak` beside it, or in
`backup_dir\HyperSpin`). Close HyperSpin first. The change takes effect the
next time HyperSpin starts. `--off --apply` clears the bit again, and `--exe`
names another copy.

## The watchdog

```text
spindoctor install-tools --tool hyperspin-watchdog --apply
spindoctor toolkit hyperspin-watchdog --self-test
```

Installing works as it does for the [idle tour](idle-tour.md). The first
command writes `HyperSpin Watchdog.bat` and, if missing,
`HyperSpin Watchdog settings.ini`, and adds the .bat to the `[Startup]` list
of HyperSpin's Startup Script, after a backup. Without `--apply` it only shows
what it would do. The watchdog then starts with
HyperSpin, waits until `StartAfterIntroMinutes` (default 2) after the intro
video has ended so loading it doesn't make the video stutter, and quits when HyperSpin closes, so it needs no `[Exit]` entry.
`--self-test` shows what it sees now: the memory in use and the limit,
HyperSpin's log, and what it would do. It restarts nothing.

In the GUI it's **Custom Wheels → Cabinet tools for HyperSpin → Start with
HyperSpin** ([what it looks like](standalone-tools.md#wiring-into-hyperspin-tools-menu)).

How it decides when to check and when to restart:

- **Checking memory.** It measures HyperSpin's address space every 30 minutes.
  From the growth it has seen, it works out how long until 75% of the limit
  and checks again at half that time. The checks come closer together as the
  line nears, but never more often than once a minute. Between checks it waits
  on HyperSpin's process and uses no CPU. HyperSpin's first 10 minutes don't
  count toward the growth. Until it has 20 minutes of growth to go on, it
  assumes 300 MB an hour.
- **Restarting.** Past 75% it restarts HyperSpin right after one of HyperSpin's
  own idle spins lands, when nobody is using the controls. Past 85% it doesn't
  wait for a spin. It never restarts while a game runs, during a game test or
  recording (`spindoctor test`, `generate-media record`), while HyperSpin isn't
  the front window, or in HyperSpin's first 30 minutes. A test that was killed
  doesn't hold it back.
- **A screen that has already died.** It also restarts HyperSpin when all of
  these hold: HyperSpin is in front, no game is running, HyperSpin had already
  reached a wheel, and nothing has been written to its `log.txt` for 15
  minutes (and at least 5 minutes longer than the idle `Time`). If HyperSpin
  never reached a wheel, the watchdog only logs it. That usually means an
  intro video HyperSpin can't play (it plays `.mp4` and `.flv`) is holding it
  on a black screen, and a restart would play the same intro.
- **The restart itself.** A black "Restarting HyperSpin" screen covers the
  desktop. HyperSpin is closed the way `toolkit exit-to-windows` closes it,
  which means its Startup Script's exit programs run but its own
  `Exit_Action` (such as `shutdown`) doesn't. LEDBlinky is told to quit, and
  is ended if its quit animation is still playing after 3 seconds. Then the
  same `HyperSpin.exe` starts again, with its intro video if it has one. The
  copy of the watchdog that the new Startup Script starts sees this one
  running and quits.

Every check goes to `.spindoctor/toolkit.log`: memory in use, the largest free
block, growth per hour, time left to the restart line, and games since the
last check. So does each restart, with how long that HyperSpin lasted and its
peak. `Restart=0` only watches and logs, which is how to measure how long
HyperSpin lasts on a cabinet.

## What it needs

In HyperSpin's `Settings/Settings.ini`:

- `[AttractMode] Active=true` and `[LEDBlinky] Active=true`. These put the idle
  spins in `log.txt`. Without them, only the 85% line restarts HyperSpin, and a
  quiet log isn't treated as a dead screen.
- A HyperSpin Startup Script as the Startup Program, for install-tools to add
  the watchdog to.

## Settings

`HyperSpin Watchdog settings.ini`, section `[HyperSpinWatchdog]`:

| Key | Default | Meaning |
|---|---|---|
| `Enabled` | 1 | 0 switches the watchdog off |
| `Restart` | 1 | 0 only watches and logs |
| `RestartAtPercent` | 75 | Restart after the next idle spin past this share of the limit |
| `ForceAtPercent` | 85 | Restart without waiting for a spin |
| `MaxCheckMinutes` | 30 | Longest time between checks |
| `MinCheckMinutes` | 1 | Shortest time between checks |
| `QuietMinutes` | 15 | A log quiet this long is a dead screen; 0 turns this off |
| `MinUptimeMinutes` | 30 | Never restart a HyperSpin younger than this |

Remove the watchdog with `uninstall-tools --tool hyperspin-watchdog --apply`.
