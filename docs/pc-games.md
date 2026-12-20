# PC games on a Windows 10 cabinet

SpinDoctor doesn't install games or change Windows settings. These notes are about PC
games that RocketLauncher's PCLauncher module starts, and the engines and ports it starts
for them, on Windows 10. Checked on Windows 10 22H2 with RocketLauncher 1.2 and PCLauncher
2.2.7: check again after an upgrade, on one game first. For adding games and setting their
PCLauncher keys, see [managing PC games](workflows.md#managing-pc-games).

## Old games: Windows' compatibility settings

Games from about 2000 to 2006 that switch the screen to 16-bit colour (DirectDraw and
Direct3D 8 games, such as early PopCap builds and DX Library games) often don't get there on
Windows 10. They stay in a small window, stop with an error such as "m_initGDI - could not
SetDisplayMode with error '16385'", or hang before their window opens. They do the same when
started outside RocketLauncher.

Windows' own compatibility layers fix most of them. A layer is a value under
`HKCU\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers`, named after the
program's full path. Try these, one at a time:

| Value | What it does |
|---|---|
| `~ DWM8And16BitMitigation` | Windows' fix for programs that ask for an 8- or 16-bit colour mode. Try it first. |
| `~ 16BITCOLOR` | The Compatibility tab's "Reduced color mode", 16-bit. |
| `~ 640X480` | The Compatibility tab's "Run in 640 x 480 screen resolution": the screen switches to 640x480 while the program runs, and back when it closes. |

```powershell
reg add "HKCU\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers" /v "E:\Games\Sample Game\game.exe" /t REG_SZ /d "~ DWM8And16BitMitigation" /f
reg delete "HKCU\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers" /v "E:\Games\Sample Game\game.exe" /f
```

The first line sets it, the second takes it out again.

- **Set it for the program that runs.** That is PCLauncher's `Application`, or the program a
  launcher starts. The value names one path, so a copy elsewhere (a game RocketLauncher
  unpacks into `7z_Extract_Path`) needs its own.
- **Set it as the Windows user the cabinet runs as.** `HKCU` belongs to one user.
- **What it fixed on a real cabinet:** with `DWM8And16BitMitigation`, early PopCap games
  switched to full screen from their own options (one then saved its own full-screen setting
  and started full screen from then on), and a DX Library game that hung at start ran.
  `16BITCOLOR` worked for that game too.
- **A game stuck in a small window** whose own full screen still fails: `~ 640X480` (layers
  can be combined: `~ 640X480 DWM8And16BitMitigation`), plus a small script that takes off
  the window's border and puts it over the whole screen. Run the script from PCLauncher's
  `PostLaunch`, or from `PostLoad()` in the game's RocketLauncher User Functions file
  (`Lib\User Functions\<System>\<game>.ahk`).

### Don't use the Windows XP modes

On a real cabinet whose administrators aren't asked before a program gets administrator
rights (`ConsentPromptBehaviorAdmin=0`), a game set to "Windows XP (Service Pack 3)" mode
(`WINXPSP3`) started with administrator rights, without a word. A program without them,
such as RocketLauncher, can't close it then: ending the process is refused ("Access is
denied") and the window ignores the close message. The exit key does nothing, and the game
stays over the frontend until someone closes it at the PC. Use the colour layers above
instead, and take a Windows XP mode off any program RocketLauncher starts.

## Vertical games: turning the screen

A vertical game made for a turned arcade monitor (many Taito Type X shooters) draws its
picture on its side. On a landscape cabinet screen, PCLauncher can turn Windows for that game
and turn it back when the game closes. A game's section in its PCLauncher INI:

```ini
[Sample Shooter]
Application=E:\Games\Taito Type X\Sample Shooter\typex_loader.exe
Parameters=game.exe
WorkingFolder=E:\Games\Taito Type X\Sample Shooter
AppWaitExe=game.exe
FadeTitle=ahk_class <the game window's class>
ExitMethod=WinClose Application
DXWndGame=true
DXWndMaximizeWindow=aspect
PreLaunch=D:\Arcade\RocketLauncher\Module Extensions\Display.exe
PreLaunchParameters=/rotate:90
PostExit=D:\Arcade\RocketLauncher\Module Extensions\Display.exe
PostExitParameters=/rotate:0
```

`spindoctor pc-set` sets these keys too (`--set KEY=VALUE`, or `--from-csv` for several
games).

- **Turning the screen:** `PreLaunch` runs RocketLauncher's own
  `Module Extensions\Display.exe` with `/rotate:90` and waits for it (unless
  `PreLaunchMode=run`) before the game starts. Use `90` or `270`, whichever turns the
  picture upright. `PostExit` runs it again with `/rotate:0` after the game closes.
- **Filling the screen:** `DXWndGame=true` with `DXWndMaximizeWindow=aspect` makes PCLauncher
  maximise the game's window in its own shape once it opens. On a 1920x1080 screen turned for
  the game, the picture fills the screen's height (about 810x1080). It is PCLauncher's only
  setting that maximises a window keeping its shape (`stretch` fills the screen out of shape).
  - It maximises the window `FadeTitle` names, so set one. Match the window by its class
    (`ahk_class …`, shown by AutoHotkey's Window Spy): a title can differ in case from the
    one you type.
  - With `DXWndGame=true`, RocketLauncher also starts its DxWnd from `Module Extensions`,
    and stops the launch if it isn't there. DxWnd needs no profile for the game, and with
    none it changes nothing.
- **Keep the game in a window** (its own windowed setting): exclusive full screen on a turned
  screen crashed a game on a real cabinet.
- **If the screen stays turned:** `PostExit` doesn't run when RocketLauncher stops with an
  error during a start. Run `Display_0.bat` in `Module Extensions` (it runs
  `display /rotate:0`), or restart Windows: the turn isn't saved, so Windows starts upright.
- **`irotate.exe`:** RocketLauncher's `Rotate()` function, which some modules use, turns the
  screen with `Module Extensions\irotate.exe` by default, or `display.exe`. On a real cabinet
  Windows Defender quarantined copies of `irotate.exe` that came with Type X games, as a
  trojan. Use `Display.exe`, as above.

### Taito Type X games

Start a Type X game through the pack's loader: `Application=<game folder>\typex_loader.exe`
with `Parameters=game.exe`, the same command the pack's `.bat` files run
(`typex_loader game.exe`), and `AppWaitExe=game.exe`. On a real cabinet some game folders had
their own small launcher (`<game>.exe`, 40 KB) that wrote a DxWnd setting and quit at once
without starting the game, so RocketLauncher waited for a window that never came and gave
up.

## Doom source ports: settings lost to a forced close

A Doom source port needs `ExitMethod=Process Close Application` so that the exit key closes
it ([one engine, many games](workflows.md#managing-pc-games)). That ends the engine at once,
before it writes its settings file. Settings changed in a game's own menus (binds, options)
are gone at the next start. Set them in the engine's settings file while it's closed.

**UZDoom 5 also needs a "last run" marker for each game type.** UZDoom 5 (checked on 5.0.3)
keeps one `[<Game>.Bindings]` section per game type in `uzdoom_portable.ini` (`Doom`,
`Heretic`, `Hexen`, `Strife`, `Chex` and others). Give each of them a `[<Game>.LastRun]`
section:

```ini
[Heretic.LastRun]
Version=1
```

- **Without it,** UZDoom 5 treats that game type's settings as an older version's at start
  and rewrites its binds. On a real cabinet the PS4 pads' stick binds were gone in Heretic, Hexen
  and Strife at every start, while Doom, which had its marker, kept them.
- **UZDoom writes the marker only when it quits by itself,** which a forced close never
  reaches. `Version=1` is what 5.0.3 writes.
- A settings file made from scratch, or a new game type, needs the markers again. GZDoom 4.14
  didn't need them.

## N64 recompilations and ports

PC builds of N64 games, recompilations (N64Recomp's "… Recompiled" games) and ports from a
decompilation (Starship, SpaghettiKart), need the original game's ROM.

- **Give them a `.z64` file.** That is the big-endian byte order: the file starts with the
  bytes `80 37 12 40`. N64 sets often hold byte-swapped files (`37 80 40 12`, the `.v64`
  order) or little-endian ones (`40 12 37 80`), whatever their extension says: on a real
  cabinet every `.n64` file of the N64 wheel was byte-swapped. Starship's readme asks for
  `.z64`, and the recompilations keep a `.z64` copy of the ROM; `.z64` copies worked in every
  port tried. Convert a copy with an N64 byte-swap tool and leave the wheel's files as they
  are. Some ports take only certain releases: on a real cabinet one recompilation refused a
  Rev A ROM and took US 1.0.
- **Pick the ROM once, from the desktop.** A recompilation opens its own "Select ROM" screen
  at its first start and keeps a copy of the ROM in `%LOCALAPPDATA%\<its name>`, for the
  Windows user who picked it. Until then every start from the wheel shows only that screen. A
  libultraship port builds its asset file (`.o2r`) beside its program from the ROM at its
  first start. Start each one once from the desktop, as the user the cabinet runs as, and
  answer its first-run questions (the ROM, a language) with a mouse.
- **Full screen:** every port tried on a real cabinet opened in a window. Turn on full screen
  in each port's own settings (its menu, or its settings file while it's closed). A port that
  takes a full-screen switch on its command line can have it in PCLauncher's `Parameters`.

## Antivirus

Windows Defender can quarantine a game's program or DLL whenever something reads it (a
scan, a copy, a hash), and the game then can't start:
[antivirus took a game file](troubleshooting.md#the-cabinet-freezes-when-a-game-starts-rocketlauncher)
says how to find what it took.
