# Cabinet integration reference

Examples for an existing HyperSpin/RocketLauncher cabinet, not an inventory
or required folder layout. Adapt paths, versions and physical mappings.
SpinDoctor's internal design is in [architecture](architecture.md).

## Directory layout

```text
<HyperSpin>/
  HyperSpin.exe
  Databases/<System>/<System>.xml
  Databases/Main Menu/Main Menu.xml
  Settings/Settings.ini
  Settings/<System>.ini
  Media/<System>/
<RocketLauncher>/
  Settings/Global Emulators.ini
  Settings/<System>/Emulators.ini
  Modules/<Emulator>/
  Data/Statistics/<System>.ini
<ROM root>/<System>/
```

HyperSpin may itself be the cabinet root; do not add an extra `HyperSpin`
directory unless one exists. Configuration/state is separate, under
`.spindoctor`. [Paths and storage](spindoctor-files.md).

## HyperSpin settings and media

Per-wheel settings are `Settings/<System>.ini`. `[navigation] random_game`
and `use_last_game` determine first/random/last starts; manage with `wheel-start`.
Close HyperSpin before changing INIs because it rewrites them on exit.

`[video defaults] path=` redirects the **whole** wheel's video lookup.
A redirect hides local `Media/<System>/Video` files, with no per-game fallback.
Check redirects after drive moves; `doctor` reports missing/hidden videos.
Relative redirect behavior is ambiguous, so prefer deliberate absolute paths
or blank for the wheel's own folder.

Game media stems must match database names exactly. Important slots include
`Images/Wheel`, `Images/Backgrounds`, `Video`, `Themes` and `Sound`.
Main Menu assets use system names, not game names.
A `<game>` entry wrapped in `<!-- -->` hides one game and leaves its file in
place; `update-db` leaves such games out.
`wheels_only` hides games without wheel art, `parents_only` hides clones, and
HyperSpin's own `roms_only` path/extensions can hide games RocketLauncher finds.
Letter-jump art lives in `Images/Letters/<character>.png`. The jump stops only
at database entries marked `index="true"`, whose `image="<character>"` names
that picture; HyperList marks the first game of each first character (of the
description, in lower case). SpinDoctor keeps the marks when it saves a list,
and passes a mark to the next game with the same first character when it
removes or renames the marked game.

[Bundled synthetic-wheel media](synthetic-wheel-media.md) and
[intro rotation](workflows.md#managing-intro-videos) are separate features.

### Screen size and HyperSearch

`[Resolution]` `Width` / `Height` in `Settings/Settings.ini` is the size HyperSpin
draws at, not a screen mode. HyperSpin 1.5 never changes the display mode: it
scales its picture to fill the screen, so a build that kept 800×600 looks soft
on a 1920×1080 screen. Set it to the screen's own size, with HyperSpin closed.
SpinDoctor takes it as the screen as well: `theme-fill` and `doctor` (Theme
video shape) size video boxes for it, and `toolkit set-resolution` sets Windows
to it.

HyperSearch's on-screen keyboard follows `KeyboardType` in
`HyperSearch.exe.config` beside `HyperSearch.exe`: `Qwerty`, `Azerty` or `AtoZ`.
Its keys keep one size whatever the screen. On a real cabinet's 1920×1080
screen the `Qwerty` keyboard came out jumbled at every `[Resolution]` tried
(800×600, 1440×1080 and 1920×1080); `AtoZ` gave a tidy A–Z grid.

### Video slots and theme overlays

A game's `Video` slot can hold a still, `<game>.png`, instead of a video. When
it holds both, HyperSpin 1.5 plays the video and never shows the still; a still
on its own shows as a still.

A theme's `Video.png` is the art drawn over its video (a TV set, a handheld's
case). HyperSpin draws it at its own size, centered on the `<video>` element's
`x`, `y` plus `overlayoffsetx` / `overlayoffsety`. So moving a video box moves
the overlay too: to keep the art in place, change the offsets by the same amount
the other way. A smaller box, or one of a new shape, can end up under the
overlay's art: on a real cabinet a DS theme's hinge hid half or more of some
games' videos until their box moved into the console's top screen.

### Bottom button bar (Special Art)

A strip of button hints along the bottom of the screen (Xbox A/B/X/Y on some
builds) is Special Art B: `Media/<System>/Images/Special/SpecialB1.swf`, and the
Main Menu's own in `Media/Main Menu/Images/Special`. HyperSpin shows it while
`[Special Art B]` has `active=true` in `Settings/<System>.ini`. Special Art A
(`SpecialA1.swf`) is often only a frame.

- **To show your panel's buttons,** change the picture in each wheel's file. On
  a real cabinet each file was one full-screen picture inside the SWF, so
  swapping that picture (an SWF editor can, leaving the rest of the file as it
  was) changed the bar.
- **To hide the bar,** set `active=false` under `[Special Art B]`, with
  HyperSpin closed.

`theme-scan` and `theme-apply` work on picture files in `Images/Special A` and
`Images/Special B` folders, so they don't see these `.swf` files.

## RocketLauncher settings and ROM lookup

Folder layout uses `Settings/<System>/Emulators.ini`, section `[ROMS]`;
flat layout uses `Settings/<System>.ini`, section `[Settings]`.
A minimal folder-layout routing entry:

```ini
[ROMS]
Default_Emulator=MAME
Rom_Path=J:\Games\MAME
```

`Rom_Path` can contain `|`-separated folders. Relative paths resolve from
RocketLauncher. Lookup includes `<name>.<ext>` and `<name>/<name>.<ext>`;
extension and game-specific emulator choices matter. Shared MAME ROM folders
need not be duplicated for every sub-wheel.

`Settings/Global Emulators.ini` supplies emulator definitions such as:

```ini
[MAME]
Emu_Path=..\Emulators\MAME\mame64.exe
Rom_Extension=zip|7z|txt
Module=MAME.ahk
```

RocketLauncher takes an emulator's keys from the first file with its section, so
an `[MAME]` section without `Emu_Path` in a system's own file hides the one in
`Global Emulators.ini`, and no game starts. `generate-config` writes no emulator
section for a new wheel. In existing settings it changes `Rom_Path` (and for a PC
wheel what its per-game INIs need), and keeps every other line. Each changed file
is backed up. With `--output-dir`, only files that would change are written, as
edited copies of the live ones.

System emulator definitions and `Games.ini` overrides can supersede defaults.
Check the effective selection, not just the global entry. `audit` uses
RocketLauncher ROM paths where configured; `check-archive-ext` compares archive
contents with effective allowed extensions, for archives RocketLauncher unpacks.

A game on several discs can be one wheel entry. RocketLauncher's Pause menu
(Change Disc) runs the module's disc step, and some emulators change discs from a
playlist: [multi-disc games](multi-disc-games.md).

### PCLauncher

PCLauncher ROM placeholders use `Rom_Extension=ini`. Distinguish:
- `Modules/PCLauncher/<System>/<game>.ini`: placeholder/launch configuration.
- `Modules/PCLauncher/<System>.ini`: module settings with game-named sections.
- `Modules/PCLauncher/PCLauncher.ini`: fallback module settings.

PC game settings can be shadowed by stale system-level entries; inspect all
levels. Filename sanitization does not change the game name expected in a
module section. `pc-fix-exe`, `pc-set`, `pc-rename` and `add-pc-system` serve
different purposes; see [PC workflows](workflows.md#managing-pc-games).
`PreLaunch` and `PostExit` run a program before the game starts and after it
closes, such as RocketLauncher's `Module Extensions\Display.exe` turning the screen
for a vertical game: [PC games](pc-games.md#vertical-games-turning-the-screen).

Synthetic wheels launch a source game through another RocketLauncher invocation.
Generated launchers handle a distinct launcher EXE, frontend IPC, `AppWaitExe`
and `FadeTitle`; do not replace them with a generic PC-game template.
Rebuild with the current version before hand-editing a stuck fade.
A pre-existing PCLauncher directory is not proof a wheel belongs to SpinDoctor.

Toolkit helpers also need module-level routing, not just a database game and
placeholder file. `install-tools --add-to-system` writes the matching pieces
and honors a system's configured ROM folder.

### Play statistics

`Data/Statistics/<System>.ini` contains per-game launch count, last-played
timestamp and accumulated time. Recent/Most Played read these.
Failed or recursive launches can leave records too; launching successfully is
not evidence every statistic is meaningful. Launch tests back statistics up
and restore them, with a journal for interrupted runs.

### Starting and closing games

- **What runs.** RocketLauncher 1.2's own code is inside `RocketLauncher.exe`. For each
  game it puts that code, the `Lib` files, the module, the User Functions and the key
  profile into one script ([the cabinet freezes when a game starts](troubleshooting.md#the-cabinet-freezes-when-a-game-starts-rocketlauncher)).
  A `HyperLaunch.ahk` beside it is source left over from HyperLaunch 3 and never runs;
  its rules differ (where 7-Zip extensions and emulator keys are read, for two). To see
  what RocketLauncher 1.2 does, read the `Lib` files and the module, or the script text
  among `RocketLauncher.exe`'s bytes (read as Windows-1252).
- **One copy of an emulator at a time.** Before it starts a game, RocketLauncher looks
  for a running program with the file name in the emulator's `Emu_Path`
  (`retroarch.exe`, `mame64.exe`), from any folder. If one is running, it writes
  “Possible duplicate launch or emulator never closed from previous launch. … is
  already running with a Process ID of …, closing RocketLauncher” to
  `RocketLauncher.log` and closes before its loading screen, so the frontend comes
  straight back with no message. Usually an earlier game's emulator didn't close: it
  crashed, a box kept it open, or its window was hidden. A copy of the same program
  started for other work blocks the wheel too; give a copy kept for that its own file
  name. On a real cabinet a MAME left running by an earlier game, and a RetroArch
  started from another folder, stopped games this way.
- **The exit key reaches the emulator.** RocketLauncher reads `Exit_Emulator_Key` from
  the game's section in `Settings\<System>\Game Options.ini`, else from `[Exit]` in the
  wheel's `RocketLauncher.ini`, else in `Global RocketLauncher.ini`, and adds `~` to
  each key, whether the setting has one or not, so the emulator gets the key as well. The
  emulator's own action on that key (a menu, leaving full screen, a pause screen) then
  happens as RocketLauncher closes it, which is harmless while the emulator still
  closes. Clear the emulator's key when its action gets in the way of the close, such
  as PCSX2's pause menu on Escape ([PS2 settings](playstation-2.md#settings)). Games
  that use Esc themselves (DOS and PC games) need a hold: `Exit_Emulator_Key=H2000:Esc`
  closes the game once Esc is held for 2 s, and a tap reaches the game.
  `Force_Hold_Key` and `Exit_Emulator_Key_Wait`, which older setups still have under
  `[Exit]`, aren't read by RocketLauncher 1.2.
- **Closing by force loses what a program writes on exit.** PCLauncher's
  `ExitMethod=Process Close Application` and `Process Close AppWaitExe`, and a module
  that ends its emulator with `Process Close` (some do when the window doesn't close in
  time), end the program at once. Most engines and emulators write their settings file
  as they quit, so settings changed in their own menus are lost, and so is anything
  else they write on the way out. Set those options in the settings file, with the
  program closed, and keep `Process Close` for programs that ignore a window close. On
  a real cabinet a Doom source port closed this way never saved the marker that keeps
  its pad binds, so it reset them at every start. An emulator ended while it reads a
  mounted disc can also leave DAEMON Tools refusing every mount
  ([troubleshooting](troubleshooting.md#library-and-launch-routing)).

### Pause menu, bezels and cursors

- **The Pause menu freezes the emulator.** While the menu is open, RocketLauncher
  suspends the emulator's process, unless the module sets `disableSuspendEmu`, and
  resumes it afterward. An emulator with its own low-level keyboard hook freezes with
  that hook, and the menu then gets no arrows or Enter, though letters and digits still
  work. On a real cabinet AppleWin did this (its "hook system keys" is on by default)
  until the module started it with `-no-hook-system-key`. It shows only when the
  emulator starts after RocketLauncher's script, as in a real launch. Turn the
  emulator's hook off where it has a setting for it, or let the module pause the
  emulator instead: `disableSuspendEmu := true` in its `HaltEmu` label, then the
  emulator's own pause command, as the ActiveGS module does. A key profile loaded the
  Internal way stays on while the menu is open, so keep its remaps inside
  `#If WinActive("ahk_class <emulator window>")`.
- **Bezels are decided before the module runs.** RocketLauncher reads `Bezel_Enabled`
  from the game's section in `Game Options.ini`, else from `[Bezel]` in the wheel's
  `RocketLauncher.ini`, else in the global one, as it builds the game's script. With
  `false` it leaves its bezel code (`Lib\Bezel.ahk`) out of the script and puts empty
  functions in its place, so `bezelEnabled := "true"` or `BezelStart()` in a module
  does nothing. There is no setting per emulator: on a wheel with two emulators,
  bezels are on or off for both, unless set per game. A module can instead show the
  bezel picture in a window of its own, just behind the emulator's, and move the
  emulator into the screen area the picture's `.ini` gives.
- **Where the game sits in a bezel.** The `.ini` beside a bezel picture, named like it
  (`Bezel.png`, `Bezel.ini`), gives the screen area in the picture's own pixels:

  ```ini
  [General]
  Bezel Screen Top Left X Coordinate=988
  Bezel Screen Top Left Y Coordinate=0
  Bezel Screen Bottom Right X Coordinate=2857
  Bezel Screen Bottom Right Y Coordinate=2160
  ```

  Without one, RocketLauncher logs “Bezel Ini file not found” and takes the screen's
  own width and height from the picture's top-left corner. A picture the size of the
  screen then has the game over all of it; a bigger one, such as a 4K picture on a
  1080p screen, has the game small in its top-left part. On a real cabinet, 4K bezels
  copied in without their `.ini` files did that, and the games filled the art's screen
  once the files were added.
- **Custom cursors.** With `Hide_Cursor=custom` under `[Desktop]`, RocketLauncher shows
  a `.cur` or `.ani` file from `Media\Cursors\<System>\<game>\`, else
  `Media\Cursors\<System>\_Default\`, else `Media\Cursors\_Default\`, in place of
  Windows' pointers. Windows clicks at the cursor's hotspot, a point stored in the
  file, not where the picture's tip is drawn. On a real cabinet a stylus drawn with its
  tip at the bottom-left and its hotspot at 0,0 touched the DS, 3DS and Vita screens
  about a pointer's height above the tip. Set the hotspot on the tip with a cursor
  editor, in every size the file holds (`Cursor_Size` picks one; left blank, Windows
  took the 32-pixel one).

## Emulator-specific integration

These are manual integration checks, not promises that migration rewrites them.

| Emulator/module | Important boundary |
|---|---|
| MAME/HBMAME | Effective `mame.ini`/`hbmame.ini` controls `cfg_directory`, `ctrlr`, `ctrlrpath`, unless RocketLauncher's MAME module gives a wheel its own: `-cfg_directory`/`-ctrlr` in `StaticParameters` or `Parameters` under `[<Wheel>]` in `Modules\MAME\MAME.ini` (or `<Wheel>.ini` there) win for that wheel, and `doctor`, `mame-inputs` and `ledblinky profiles` read that wheel's cfg folder and ctrlr file. Empty/crash-truncated `default.cfg` can silently reset the panel. Preserve a working map. Keys a program sends (DS4Windows, AutoHotkey) need `keyboardprovider dinput`; builds before 0.172 can't take them: [PS4 pads](ps4-pads.md#builds-that-ignore-keys-a-program-sends). |
| Cxbx-Reloaded | `settings.ini` beside `cxbx.exe` (else the user's AppData) holds the core setting, pads and profiles; the module can set them per game. A second build needs its own emulator entry. [Xbox games](xbox.md). |
| Azahar (3DS) | Portable when `user\` sits beside `azahar.exe`; `user\config\qt-config.ini` ignores any value whose `\default` line says `true`. Hidden helper windows: wait for the game window's title. Decrypted dumps only. The Mii list starts empty, and the Mii face data (system title `0004009B00010202`) must come from your own console: [3DS Miis](nintendo-3ds.md#miis). [3DS games](nintendo-3ds.md). |
| melonDS (DS, DSi) | Portable: `melonDS.toml` beside `melonDS.exe`, written back when melonDS closes, so edit it only while it is closed. No stock module; a module sets screen rotation and DS/DSi mode in the file before each start. F9 and Shift+F9 open file boxes: pause-menu save states 1–8 only. DSiWare doesn't start in it (white screen). [DS games](nintendo-ds.md). |
| melonDS DS core (DSi, RetroArch) | Runs DSiWare: installs each game into the NAND image for the session (TMD from Nintendo's update server once), saves outside it. `dsi_bios7.bin`, `dsi_bios9.bin`, the NAND and DSi firmware in RetroArch's `system`. RocketLauncher's RetroArch module needs a "Nintendo DSi" line and has to bring the window forward; a borderless window (`Fullscreen=false` in the module's per-system INI) lets a stylus cursor show. DSiWare zips with a hex-named file need it renamed to `<game>.nds`. [DSi games](nintendo-dsi.md). |
| EKA2L1 (N-Gage) | Portable: `config.yml`, `bindings\default.yml` and `Data\` beside `eka2l1_qt.exe`; both files are written back when it closes. No stock module: `--mount writeable "<card folder>" --runng --fullscreen` (`--run <UID>` for a card with other apps); a zip card is mounted read-only and unpacked afresh at every start. Hide the console it opens for command-line options, and switch off its update check at start (`noAutoCheckUpdate`). Some card dumps lack N-Gage system libraries ("System error"). Its bundled SDL 2.0.20 lists no DS4Windows pads. [N-Gage games](nokia-ngage.md). |
| PCSX2 2.x (PS2) | Portable with `portable.ini` beside `pcsx2-qt.exe`: `inis\PCSX2.ini`, written back when PCSX2 closes. The stock module is for 1.x (wx windows, plugins). Start with `-batch -nogui`, wait for the window titled with the game (the main window is there from the start, hidden), and keep the keyboard focus on it for a panel. `ConfirmShutdown = false` and no Escape hotkey. [PS2 games](playstation-2.md). |
| PPSSPP (PSP) | `memstick\PSP\SYSTEM\` beside `PPSSPPWindows64.exe` holds `ppsspp.ini` (settings) and `controls.ini` (keys). A game's own `<game ID>_ppsspp.ini` there replaces the whole key map, not only the keys it changes. Some games say the memory card is full on the default 16 GB memory stick: [PPSSPP per-game files and the memory stick](#ppsspp-per-game-files-and-the-memory-stick). |
| BigPEmu (Jaguar) | With `-localdata`, `UserData\BigPEmuConfig.bigpcfg` (JSON) beside `BigPEmu.exe`, written back every time BigPEmu closes. No stock module: `BigPEmu.exe "<game>" -localdata`, the game first; give the window its place and size on the command line (`-noborder -windowx -windowy -forcewidth -forceheight`), because `-setcfgprop` can't switch the display mode at start. Its default keys are letters; pads are bound by DirectInput instance GUID. [Jaguar games](atari-jaguar.md). |
| Demul (Naomi, Atomiswave, Hikaru) | 0.5.7 and 0.7a can run side by side, each with its own module and `Demul.ini`. 0.7a quits on `-run=naomi2` (Naomi 2 games run with `-run=naomi`) and wants MAME's BIOS zips; 0.5.7's module leaves games in a small window unless the gpuDX11 plugin draws them: [Naomi and Atomiswave in Demul](sega-dreamcast-naomi.md#naomi-and-atomiswave-in-demul). |
| Flycast (Dreamcast, Naomi, Atomiswave) | Portable: `emu.cfg` and `mappings\` beside `flycast.exe`; BIOS, VMU saves and NVRAM in `data\`. `emu.cfg` is written back when Flycast closes; `-config` values on the command line last one run. No stock module: `flycast.exe "<game>"`, a Dreamcast disc unpacked first, a Naomi or Atomiswave zip as it is (Flycast knows the set by the zip's name). No disc hotkey or playlist. [Dreamcast and Naomi games](sega-dreamcast-naomi.md). |
| Vita3K (PlayStation Vita) | Portable when `portable\` sits beside `Vita3K.exe`: `portable\config.yml` and the Vita file system `portable\fs` (games in `ux0\app\<title ID>`). Runs installed games only, by title ID: `--frontend sdl -w -r <title ID> -F`; `-w` keeps `config.yml` from being written back. No stock module. No-Intro `.psv` cartridge images lack the cartridge key and need each game's NoNpDrm license. `psn-signed-in` has no switch and some games need it on, so a module sets it per game. Games and add-ons can sit on another drive through `ux0\app\<title ID>` and `ux0\addcont\<title ID>` junctions. [PlayStation Vita](playstation-vita.md). |
| Project64 (64DD disks) | LuigiBlood's 64DD build of Project64 2.4 runs original `.ndd` disks with the stock `Project64 (v2.x).ahk` module, whose notes say only conversions work. `Config\Project64.cfg` (written back when Project64 closes) names the 64DD BIOS under `[default]` as `Disk IPL ROM Path=`; without it a file box asks for the IPL. Saves go to `<disk name>.ndr` beside the disk, so keep disks unzipped. RetroArch's mupen64plus_next can't start a disk alone. [64DD disks](nintendo-64dd.md). |
| PokeMini (Pokemon Mini) | Its own full screen stretches the 3:2 picture to the screen's shape, and `fullscreen=yes` in `pokemini_win32.cfg` wins over the command line. For the right shape, run it in a borderless window sized to the picture: [PokeMini full screen](#pokemini-full-screen). |
| Casual Games | `gamePath` override or `<Rom_Path>/<game>.exe` / `<game>/<game>.exe` must resolve. A placeholder alone is insufficient; stray text files can match the wrong title. |
| Daphne | `.txt` framefile contains real timing data; first line is the video directory. Chip ROMs live under `<homedir>/roms`. A framefile is not an empty placeholder. `.m2v.bf` and `.ogg.bf` files aren't video: [Daphne video files](#daphne-video-files-and-hypseus-singe). |
| Daphne Singe | Module expects matching `.singe` and `.txt`; script-relative assets depend on the emulator working directory. Action Max and ALG layouts differ. |
| ALG Singe | `SingePathUpdate`/`ForcePathUpdate` can perform a one-time path rewrite; inspect both loaded scripts and their `dofile` dependencies, then disable forced rewriting. Preserve writable game configs/high scores. |
| Hypseus Singe | Its free 3.0.2 Windows build shows a nag screen before the game, it rewrites Daphne's video index files, and its key file takes SDL3 key names: [Hypseus Singe](#daphne-video-files-and-hypseus-singe). |
| Sega Model 2 1.1a | Each game's controls are a binary `CFG\<set>.input`; checked "analog input" boxes make driving games ignore keys. `EMULATOR.INI` `HoldGears`: [Model 2 key files](#sega-model-2-driving-games-that-ignore-keys). |
| Supermodel (Model 3) | 0.4 builds ran, but didn't start through RocketLauncher's SuperModel module: [Supermodel 0.4](#supermodel-04-builds). |
| ZiNc | Its Namco System 11 player loads `c:\pr1data.8k`; without it those games crash at start: [ZiNc](#zinc-namco-system-11-games). With a bezel it plays in a small window ([troubleshooting](troubleshooting.md#library-and-launch-routing)). |
| Dolphin | Use a module compatible with the installed wx/Qt generation. Verify actual window title/class, fullscreen and focus. RVZ is already compressed and must be permitted in effective `Rom_Extension`. |
| Phoenix Jaguar | The configured XML library's `<Dump>` paths and cartridge selection can remain stale even when RocketLauncher passes the new ROM path. BIOS paths are separate. |
| RetroArch | Many wheels can share one RetroArch, and each can still move on its own through its `Emulators.ini` section and `Modules\RetroArch\<wheel>.ini`. Moving wheels from a 1.7-era RetroArch to a current one changes hotkeys, picture position, save folders and core options: [moving to a current RetroArch](#moving-retroarch-wheels-to-a-current-retroarch). MSU-1 (SNES CD) packs need renaming: [MSU-1 packs](#msu-1-snes-cd-packs). The module's Pause-menu state keys, its core options and `.chd` for the NEC CD systems: [the RetroArch module](#rocketlaunchers-retroarch-module); options for one wheel or game: [per-wheel options](#options-for-one-wheel-or-one-game). |
| ScummVM | The module reads `scummvm.ini` from `CustomConfig` (module INI, relative to the RocketLauncher folder), else from `%APPDATA%\ScummVM\`; a list kept beside the exe (a portable setup) is read only through `CustomConfig`. Per-game `path=` values inside it survive a ROM drive change; update deliberately. `doctor` checks both. |
| SSF (Saturn) | Once a game has run, its own `Setting\Saturn\<product code>_<title>.ini` wins over `SSF.ini`, keys included: [SSF per-game settings](#ssf-per-game-settings). Discs come through the virtual drive. Change Disc in the Pause menu closes SSF in full screen: [Saturn discs](multi-disc-games.md#sega-saturn-on-ssf). |
| Virtual-drive systems | Reinstall the correct drive type and update `Virtual_Drive_Path`/drive letter; changing the ROM root alone is insufficient. If DAEMON Tools refuses every mount after an emulator was closed by force: [a stuck virtual drive](troubleshooting.md#library-and-launch-routing). |
| Home computers (AppleWin, SimCoupe, WinVICE, Jynx, XM6 TypeG, MESS) | Games stop at a prompt unless the disk, a module command (`Command=` with `{Space}`) or a script starts them; joysticks are keys, so a panel needs a key file kept to the emulator's window. AppleWin shows its About box until `Configuration\Version` matches the exe and needs `-no-hook-system-key` for the Pause menu; WinVICE's keysets follow `DefaultJoyPort`; Jynx takes the 96K model only from a settings file; XM6 save states carry their own settings and disk paths. MAME/MESS run an `-autoboot_script` again after every reset. [Home-computer wheels](computer-wheels.md). |
| Other emulators | Inspect internal ROM/save paths, module INIs, framefiles and per-game overrides after a move. |

### Arcade emulators

Notes for arcade wheels. Flycast and Demul (Naomi, Atomiswave, Hikaru) have their own
page: [Dreamcast and Naomi games](sega-dreamcast-naomi.md).

#### A MAME wheel with its own settings

RocketLauncher's MAME module reads a wheel's options from the section of
`Modules\MAME\MAME.ini` named after the wheel (its system name). Its `StaticParameters` go
on the command line of every game on the wheel, so one wheel can have a MAME settings
folder of its own:

```ini
[Casino]
StaticParameters=-ctrlr <ctrlr file> -cfg_directory cfg\casino
```

- **A wheel reads only its own section.** The `[MAME]` section's `StaticParameters` go to
  the wheel named `MAME` alone, so repeat in the new section whatever else that one
  passes (a `-ctrlr` file, say).
- **MAME then reads `default.cfg` from that folder and writes each game's `<set>.cfg`
  there**, and the other wheels' files are left alone. Start from a copy of the main
  `default.cfg` and change only what the wheel needs: binds in `default.cfg` win over the
  `-ctrlr` file.
- **A casino and mahjong wheel** is the usual reason. Mahjong games read the tile letters
  (A to N) plus Kan, Pon, Chi, Reach and Ron, and poker and slot games read holds, reel
  stops, Bet, Deal and Take, keys the main `default.cfg` often gives other jobs. One
  layout for every game on the wheel (holds and reel stops on the same buttons) is easiest
  to learn.
- **Games with keys of their own:** many casino games' MAME drivers give door switches,
  book-keeping, service and attendant inputs (key-in, key-out, payout) keys of their own,
  often keys a panel sends for other buttons. Give each such game its own `<set>.cfg` in
  the wheel's folder, with doors and test switches on no key and attendant inputs on spare
  buttons: bind them in MAME's menu for that game, and MAME writes the file.
- **First start:** many casino sets stop at an operator setup screen or a memory error
  until they are set up once, with the game's operator keys, a door switch or DIP switch,
  or a few starts in a row. MAME keeps the result in `nvram\<set>` (its `nvram_directory`,
  shared by every wheel on that MAME): set each game up once and keep that folder with the
  game. Some machines never get past it in MAME; leave those off the wheel.

#### A MAME wheel with its own ROM folder

The MAME module gives MAME a `-rompath` of the wheel's `Rom_Path` folders plus the
module's `MAME_BIOS_Path` (under `[Settings]`; by default the `roms` folder beside the MAME
program), so `rompath` in `mame.ini` isn't used.

- A clone loads the ROMs it shares with its parent from the parent's zip, a game on a BIOS
  (Neo Geo, PlayChoice-10) needs the BIOS zip, and some games need a device's zip. All of
  them have to be in those folders. With split or non-merged sets that means:
  - taking a parent off a wheel (to keep only its English clone, say) has to leave the
    parent's zip in the folder, also when MAME marks the parent "not working";
  - a wheel with a folder of its own (a wheel of hacks, a collection) needs a copy of
    every parent, BIOS and device zip its games use, from the same MAME version.
- `mame -listxml <set>` shows what a game needs: `cloneof` and `romof` name its parent or
  BIOS set, and each `<device_ref>` a device, whose own entry lists the ROMs it has.
- Check a folder on its own with `mame -rompath "<folder>" -verifyroms <set>`, run from the
  MAME folder: a missing parent, BIOS or device zip shows as missing ROMs.

#### Sega Model 2: driving games that ignore keys

Model 2 Emulator 1.1a keeps each game's controls in a binary `CFG\<set>.input` beside the
program, written from **Game > Configure Controls...**. In that list, a box beside each
analog control (steering, gas, brake) turns on analog input. While it is checked, that
control reads only the joystick axis it names and ignores keys, even keys bound to it: on
a keyboard panel a driving game takes Start and Coin but doesn't steer, speed up or brake.

- **To fix it,** uncheck the boxes in **Configure Controls...**, or, with the emulator
  closed, set the file's last 8 bytes to `00`: they are the boxes, one byte per analog
  control, `01` for checked. In Daytona USA, for one, Left and Right then steer, and Up and
  Down are gas and brake.
- **The file** has one 32-bit little-endian word per input, in an order that depends on the
  game (the files are 68 to 104 bytes). A key is its DirectInput scan code (`0x13` R,
  `0x1F` S), `0x1n0` is joystick 1's button n (`0x1A0` button 10), and `0x1000` in an axis
  word inverts the axis. Find a word by comparing with a file of the same game whose keys
  you know, and edit byte for byte.
- **One binding per input:** a key and a wheel or pad can't share an input.
- **Gears:** `HoldGears=1` under `[Input]` in `EMULATOR.INI` puts the gear back in neutral
  when its key is let go, so a gear button has to be held; `0` keeps the gear, which suits
  panel buttons.

#### Supermodel 0.4 builds

RocketLauncher's SuperModel module (written for r271-era builds) starts Supermodel
minimized and waits for an active window titled `Supermodel` of class `SDL_app`. Supermodel
0.4 (`0.4-20261213-git-4eb6418` for Windows) loaded every set of a Model 3 wheel, and
started through the module it ran too (its log showed the set, the NVRAM and OpenGL up),
but RocketLauncher never got its window, and none of five games started. Most stopped with
"There was an error waiting for the window "Supermodel ahk_class SDL_app" to become
active"; one, with a bezel on, with `RLDLL.hideWindowTitleBar - Exception thrown`. The
cause wasn't found, so keep the wheel on r458 until a module is shown to work with 0.4, and
try a new build in a folder of its own, with its own emulator entry.

A move to 0.4 changes more:

- **`Config\Games.xml`** no longer lists some older dumps that sets still hold; such a zip
  doesn't load until its entry is added back.
- **NVRAM and save states:** several games have new set names, so their `NVRAM\<set>.nv`
  files must be renamed to match, and r458's save states don't load.
- **Anything tied to the program's path** (a keymapper's per-program profiles) has to
  follow it to the new folder.

The same "to become active" error also comes now and then on r458; a second start passes.

#### ZiNc: Namco System 11 games

ZiNc's Namco System 11 player, `s11player.dll`, loads `c:\pr1data.8k`, a fixed path at the
root of drive C:. Without that file every System 11 game (Tekken and Soul Edge, for
example) crashes as it starts. The file is a 512 KB ROM from Namco's Prop Cycle board:
MAME's `propcycl` set has the same file under the same name.

- Put it at `C:\`, or
- change the path inside the DLL to `pr1data.8k` (the text `c:\pr1data.8k` without `c:\`,
  the 3 bytes left over set to zero) and put the file in ZiNc's own folder, which is its
  working folder when RocketLauncher starts it.

#### Daphne video files and Hypseus Singe

- **`.m2v.bf` and `.ogg.bf` files aren't video.** Some packs keep a `vldp_dl` folder of them
  beside `vldp`. They aren't MPEG (a real `.m2v` starts with the bytes `00 00 01 B3`; these
  look random), and Daphne can't play them. A game whose framefile folder holds only `.bf`
  files can't run, though its ROM and "video" both seem to be there: it needs plain `.m2v`
  and `.ogg` files with the names its framefile gives. Don't count them as a game's video,
  and keep video tools (converters, size and duplicate checks) away from them.
- **Hypseus Singe** is a newer engine for Daphne and Singe games:
  - Its only free Windows build of 3.0.2 is the "nag" build. On about half the starts it
    holds a "Support this project to remove nags" screen for about 13 seconds before the
    game; `-nosplash` brings that screen up rather than skipping it. The full build is
    paid.
  - The first time it starts a game it rewrites the game's video index (the `.dat` beside
    its `.m2v` in `vldp`) in its own format. Daphne 1.0.12 rebuilds it in Daphne's format
    at its next start of that game, which then takes longer. Try Hypseus on a copy of
    `vldp`, or back up the `.dat` files first.
  - Its key file, `hypinput.ini`, takes SDL3 key names or numbers, not the SDL 1.2 numbers
    of Daphne's `dapinput.ini`. A name it doesn't know (it has no F15) becomes key 0, which
    matches keys nobody bound, as in Daphne ([the volume key row](troubleshooting.md#controls-and-guns));
    give an unused slot the number `1073741928` (SDL3's F15) instead.

### SSF per-game settings

SSF 0.12 (Sega Saturn) reads `SSF.ini` only for a game it has never run. After
that it keeps the game's settings in `Setting\Saturn\<product code>_<title>.ini`
beside `SSF.exe` (for example `MK-81019_ASTAL.ini`) and uses that file, so later
changes to `SSF.ini` don't reach the game. That includes the ones RocketLauncher's
SSF module writes there before each start.

- **Keys:** each game's file has its own `Pad0_0_0` (player 1) and `Pad1_0_0`
  (player 2) lines. After changing the panel layout in `SSF.ini`, copy those two
  lines into every file in `Setting\Saturn\`, with SSF closed; otherwise the games
  played before keep the old keys.
- **Module options:** the module's per-game options (a `[<game>]` section in its
  INI, such as `SH2enabled`, `ForceRegion` or `BusWait`) are written to `SSF.ini`
  only. For a game that has already run, change its own file too, or set
  `DeleteCachedSettings=true` for it: the module then deletes the game's file
  before each start, and SSF reads `SSF.ini` again. The module reads `UseBIOS`
  from `[Settings]` only, never from a game's section.
- **SH-2 cache:** a few games need SH-2 cache emulation, Astal the best known.
  Some setups keep an older SSF build just for it. One build is enough once the
  game's own file has `SH2Cache="1"` (with `SH2enabled=true` in the module INI).

### PPSSPP per-game files and the memory stick

PPSSPP (1.20 when this was written) keeps its settings in `memstick\PSP\SYSTEM\`
beside `PPSSPPWindows64.exe`: `ppsspp.ini` for the settings, `controls.ini` for the
keys. A game can have its own file there too, `<game ID>_ppsspp.ini`, named by the
game's product code (`ULUS10062`, `NPUZ00016`), which PPSSPP reads from the game. It
is made by **Create Game Config** on the game's screen in PPSSPP, or by hand, and
PPSSPP reads it only while that game runs.

- **A game's own file replaces the whole key map** (from PPSSPP's source). PPSSPP
  starts again from its factory keys, then takes each PSP button from the file's
  `[ControlMapping]` section, and a button the section doesn't list gets no key.
  `controls.ini` isn't read for that game, and a file with no `[ControlMapping]` gets
  PPSSPP's factory keys, not the panel's. Copy the whole `[ControlMapping]` section
  from `controls.ini` into the game's file and change only the lines that game needs.
  After changing the panel's keys in `controls.ini`, change every game's file too.
  Edit them with PPSSPP closed.
- **LEDs:** `ledblinky profiles` reads only `controls.ini`, so a game with its own key
  file lights the keys the other games use.
- **"The memory card is full":** some PSP games, PSN and Minis games among them, can't
  handle the free space PPSSPP reports for its default 16 GB memory stick, and say
  there is no room to save. PPSSPP reports a 1 GB stick only to the games on its own
  list (`[ReportSmallMemStick]` in `assets\compat.ini`, 11 games in 1.20.4). For every
  game, set it in `ppsspp.ini`, with PPSSPP closed:

  ```ini
  [SystemParam]
  MemStickSize = 1
  ```

  The number is in GB, and it is a setting for all games: a game's own file can't
  change it. Only the number games see changes. Each game is told the stick's size
  minus its own saves (save states don't count), never more than the drive really has
  free, and no save file is touched.

### PokeMini full screen

PokeMini 0.60 for Windows (`PokeMini.exe`, with `pokemini.cfg` and
`pokemini_win32.cfg` beside it) stretches its picture to the screen's shape in full
screen, so the Pokemon Mini's 3:2 screen (96×64) comes out wide on a 16:9 screen. In a
window it fits the picture to the window instead, whatever the window's shape.
RocketLauncher's PokeMini module starts it with `-fullscreen` unless its `Fullscreen`
setting is `false`.

- **`fullscreen=` in `pokemini_win32.cfg` decides.** With `fullscreen=yes` the game
  starts full screen even when the command line has no `-fullscreen` (PokeMini's
  readme lists `-windowed` for its SDL build only). Set `fullscreen=no` with PokeMini
  closed: it writes the file back when it closes.
- **Size the window to the picture.** PokeMini draws the picture inside a 32-pixel
  border on each side of the window, so for a 3:2 picture H pixels tall the window is
  1.5 × H + 64 wide and H + 64 tall. Take off its title bar, border and menu, center
  it on a black background and keep it on top: in the module, once the window is open.
- **Windows caps a window's height** at `SM_CYMAXTRACK` (1100 on a 1080-line screen),
  so there the picture can be at most 1036 lines tall, about 96% of the screen.

### Moving RetroArch wheels to a current RetroArch

Older cabinets often run several RetroArch copies of different ages (one for most
wheels, others for a few systems). They can all move to one current RetroArch
(1.22 when this was written), wheel by wheel, beside the old copies until the last
one moves.

- **One wheel at a time:** RocketLauncher reads a wheel's own `[<emulator>]` section
  in `Settings\<wheel>\Emulators.ini` before `Global Emulators.ini`, and
  `Modules\RetroArch\<wheel>.ini` before the module's own INI. Copy the emulator's
  global section into the wheel's file and change only `Emu_Path`; set the new
  `ConfigFolder` and `LibRetro_Core` in the wheel's module INI. The module loads
  cores from the `cores` folder beside `Emu_Path`, and uses `config\<system>.cfg`,
  else `config\<core>.cfg`, else `retroarch.cfg`. A core the new copy doesn't have
  stops every game set to it: `doctor`'s **RetroArch cores and hotkeys** check lists
  them, game sections included, with the closest core the copy has.
- **Build each config from the new version's own:** a config from a 1.7-era
  RetroArch lacks the hotkey lines added since, and RetroArch then uses their
  factory keys, several of which are letters a keyboard encoder sends (slow
  motion, netplay). Run the new version once with `-c <new file>` and close it
  normally, so it writes every setting; then copy over the panel binds and picture
  settings, and set the hotkeys you don't use to `nul`. The same check lists configs
  that leave a hotkey on a factory key the panel sends.
- **Start-up popup:** current versions show the game and core name as a game
  starts (`menu_show_load_content_animation`) and other notices of their own
  (`notification_show_*`). Set the ones you don't want to `"false"`.
- **Picture position:** current versions center the custom viewport and then add
  `custom_viewport_x` / `custom_viewport_y`. A module `CustomViewportX` that
  centered the picture in a 1.7-era RetroArch now shifts it; use `0`.
- **Saves:** current versions sort saves and states into a folder per core by
  default. Set `sort_savefiles_enable` and `sort_savestates_enable` to `"false"`
  to keep the old folders. An older copy of the RetroArch module (2.4.1, kept for
  one system on some setups) passes `-s` / `-S` on the command line; a current
  RetroArch then ignores the config's save folders and keeps that system's saves
  in `saves\` and `states\` beside `retroarch.exe`.
- **Core options:** each core keeps its own `config\<core name>\<core name>.opt`.
  With `game_specific_options = "true"`, a game's own `config\<core name>\<content
  name>.opt` is read instead, for every option: those it lacks take the core's
  defaults, not the core file's values, and RetroArch writes every option into it
  when the game closes. So a change to the core's file has to go into each game's
  file too. When a core is replaced (4DO by Opera for 3DO, for example), copy the old
  options under the new core's names. Opera boots a built-in BIOS unless
  `opera_bios` names the real one in `system\`.
- **Pads:** with DS4Windows' virtual DualShock 4 pads, the `dinput` joypad driver and
  RetroArch's `autoconfig\dinput\DUALSHOCK_4.cfg` profile give pad 1 to player 1 and
  pad 2 to player 2. The `sdl2` driver of RetroArch 1.22's Windows build (SDL 2.0.14)
  listed no DS4Windows pads on the cabinet checked. Leave the pad binds in the system
  config `nul`, so the profile applies, and keep the panel's keyboard binds beside them:
  [PS4 pads](ps4-pads.md#emulators-and-the-dualshock-4-copies).
- **Bezels:** overlays named with full paths still point at the old copy's
  `overlays` folder, and so may other emulators that borrow a bezel from it. Copy
  them into the new folder and repoint the module INIs' `Overlay=` lines before
  archiving the old copy.

#### MSU-1 (SNES CD) packs

MSU-1 packs made for bsnes v0.9x load through a `.bml` manifest that names the ROM
(`program.rom`), the MSU-1 data file and every track (`track number=N
name=<file>.pcm`). Current bsnes and Snes9x cores don't read those manifests. They
load `<game>.sfc` and look beside it for `<game>.msu` and `<game>-N.pcm`.

- **Rename from the manifest:** the ROM it names becomes `<game>.sfc`, its data file
  `<game>.msu` (an empty one is fine), and each track the `-N.pcm` of its track
  number. Older `cartridge` manifests have no track lines and use `track-N.pcm`.
  Tracks a manifest lists but the pack never shipped stay missing, and the game
  plays its own music there. Copy the manifest's save file (`save.ram`) to the new
  save folder as `<game>.srm`.
- **Remove `bml` from the emulator's `Rom_Extension`**, so RocketLauncher picks the
  `.sfc`.
- **Use Snes9x:** with RetroArch 1.22's bsnes core, the packs tried streamed
  their tracks but showed a black picture, and a Cx4-chip game stayed black even
  with its `cx4.data.rom`. Snes9x showed the picture and played the tracks for
  all 39 packs checked. Check a screenshot, not only the music.
- **Checking with the sound off:** while a core streams a track it holds
  `<game>-N.pcm` open, so opening that file exclusively fails. That shows MSU-1
  working in a muted or hidden test.

#### PC Engine turbo (Beetle cores)

The PC Engine pad has a turbo switch for each button, and RetroArch's Beetle PCE Fast
and Beetle SuperGrafx cores copy the switch, not a button you hold (from the cores'
source):

- **PCE Fast:** with `pce_fast_turbo_toggling = "enabled"`, RetroPad X switches turbo
  on or off for button I, and Y for II ("Pad 1 Button II Turbo ON"); holding the
  button then fires it every few frames (`pce_fast_turbo_delay`).
  `pce_fast_turbo_toggle_hotkey` moves the switches to L3 and R3.
- **SuperGrafx:** `sgx_turbo_toggle = "switch"` works the same. `"dedicated"` makes X
  and Y fire I and II while held, but by the core's code only on the first pad: the
  flag that turns it on is shared, and player 1 uses it up.
- **On a cabinet** that means a press of the switch button in every game, as each start
  begins with turbo off, and neither core's turbo works in 6-button mode.
- **RetroArch's own turbo** (`input_turbo_mode`) doesn't fill the gap: its Classic
  modes are a chord (hold the button, tap Turbo), and its Single Button modes fire one
  button (`input_turbo_button`, the same for every player), so a player gets turbo on
  I or II, not both.
- **For turbo while held,** leave the switches off and let a key file fire the panel's
  own I and II keys: [hold-to-fire turbo](controller-input.md#hold-to-fire-turbo).
- **Old option names do nothing:** option files from older cores can hold
  `pce_p0_turbo_I_enable` to `pce_p4_turbo_II_enable`, `pce_Turbo_Toggling` and
  `pce_Turbo_Delay`; current cores read only the names above.
- **A game with its own options file** keeps its own values: see core options above.

**L2 is the Mode Switch.** Both cores put the 2/6-button switch on RetroPad L2
("6-button mode selected for pad 1"), and RetroArch's DualShock 4 profile puts the
pad's L2 trigger there, so a light squeeze flips the game into 6-button mode. A core
remap file switches it off for every game on the core, with the other RetroPad
buttons a 2-button game doesn't use (on a DualShock 4, Square and Triangle are X and
Y). It is `config\remaps\Beetle PCE Fast\Beetle PCE Fast.rmp` (SuperGrafx:
`config\remaps\Beetle SuperGrafx\Beetle SuperGrafx.rmp`), with these eight lines for
player 1 and the same for `input_player2_…`:

```ini
input_player1_btn_x = "-1"
input_player1_btn_y = "-1"
input_player1_btn_l = "-1"
input_player1_btn_r = "-1"
input_player1_btn_l2 = "-1"
input_player1_btn_r2 = "-1"
input_player1_btn_l3 = "-1"
input_player1_btn_r3 = "-1"
```

- **RetroArch reads remap files only with `auto_remaps_enable = "true"`** in the
  system's config.
- **It rewrites the file:** with `remap_save_on_exit = "true"` it writes the remap back
  when a game closes, in its own form: lines for buttons the core doesn't list are
  dropped, and device, port and turbo lines are added. The buttons stay off.
- **A game made for the 6-button pad** can start in that mode instead:
  `pce_fast_default_joypad_type_p1 = "6 Buttons"` (`sgx_default_joypad_type_p1` on
  SuperGrafx) in its own options file.

#### RocketLauncher's RetroArch module

RocketLauncher's `RetroArch.ahk` (2.4.3, and 2.4.1 kept for one system on some
setups) needs a few things set around it with a current RetroArch:

- **Pause menu save states:** RocketLauncher's Pause menu saves and loads a state by
  pressing the keys in the emulator's `Pause_Save_State_Keys` and
  `Pause_Load_State_Keys` (`Emulators.ini`). On a real cabinet they are RetroArch's
  default keys: F6 (state slot down) four times, F7 (slot up) once for each slot
  after the first, then F2 (save state) or F4 (load state). Keep
  `input_save_state = "f2"`, `input_load_state = "f4"`,
  `input_state_slot_decrease = "f6"` and `input_state_slot_increase = "f7"` when the
  other hotkeys go to `nul`. Older system configs there had save state on F3 and the
  slots on F1 and F2, so the Pause menu's save did nothing on those wheels.
- **Core options in the module INI do nothing:** the module reads a few core options
  from its INI, per system or per game (`Handy_Rotation`, `Nestopia_*`, `Mupen_*`,
  `PSX_*`). Version 2.4.1 writes them into `retroarch-core-options.cfg` (beside
  `retroarch.exe`, or in the config folder), the one options file of older RetroArch
  versions. A current RetroArch takes a core's options from its own `.opt` (see core
  options above), and 2.4.3 doesn't name a file for them at all: `RocketLauncher.log`
  shows `LoadProperties` and `SaveProperties` with an empty file name. Set such
  options in the core's or the game's `.opt`. Values an older copy kept in its
  `retroarch-core-options.cfg` don't move with a wheel either: copy each core's lines
  into its `.opt`.
- **`.chd` for PC Engine CD, TurboGrafx-CD and PC-FX:** Beetle PCE Fast and Beetle
  PC-FX read `.chd`, but the module checks the game's extension for these systems
  first and stops with "RetroArch only supports … games in ccd or cue format" for
  any other. In `RetroArch.ahk`, the checks under `LibRetro_PCECD|LibRetro_TGCD` and
  `LibRetro_PCFX` test `"\.ccd|\.cue"`; make both `"\.ccd|\.cue|\.chd"`, and add
  `chd` to the emulator's `Rom_Extension`. Change the module before moving a
  converted game's archive out of the ROM folder. A replaced or updated module loses
  the change. `doctor`'s "Games unpacked at start" check suggests `.chd` for these
  games: [unpacked at every start](troubleshooting.md#library-and-launch-routing).
- **Another core for one game:** the module reads `LibRetro_Core` from the game's own
  `[<game>]` section before the system's, so one game can run on another core of
  its system. Try it when one game fails while the rest of its wheel starts, and
  RetroArch's log says "Failed to load content". A Nestopia core from 2018, for one,
  refused Famicom games on Konami's VRC mappers (iNES mappers 21, 23 and 25), most
  of them fan translations; Mesen ran all of them.

#### Options for one wheel or one game

With `game_specific_options = "true"`, RetroArch takes a core's options from the
first of these it finds: the game's own `config\<core name>\<content name>.opt`, its
folder's `config\<core name>\<folder name>.opt`, and the core's
`config\<core name>\<core name>.opt`. The folder file is named after the folder the
game file is in, so it gives one wheel its own options when wheels share a core; it
doesn't apply to a game RocketLauncher unpacks into its temp folder first. Like a
game's own file, it replaces the core's file for every option: make it a full copy
of the core's file with only the lines that differ changed, and copy a later change
to the core's file into it too.

- **Turned games (Atari Lynx):** the module's `Rotation` sets RetroArch's
  `video_rotation`, which turns the picture only. The D-pad stays as it was, so the
  stick moves a turned game a quarter turn off. The Handy core turns both:
  `handy_rot = "90"` or `"270"` in the game's own `config\Handy\<game>.opt`, with
  `Rotation=0` for that game in the module INI. Handy's `"Auto"` turns only games
  whose file marks them as vertical, and some vertical games' files don't. On a real
  cabinet, a Lynx wheel that turned every game with `Rotation=1` and back with a
  `handy_rot` line in the old copy's `retroarch-core-options.cfg` showed all its
  games sideways after the move to RetroArch 1.22.
- **A US System Card for TurboGrafx-CD:** Beetle PCE Fast starts CD games on the
  System Card its `pce_fast_cdbios` names: `"System Card 3"` by default, the
  Japanese Super CD-ROM² card (`syscard3.pce`). So US TurboGrafx-CD games open on a
  Japanese start screen, and Select there (often the panel's Coin) opens the card's
  backup RAM menu, in Japanese too. For the TurboGrafx-CD wheel alone, add
  `config\Beetle PCE Fast\<ROM folder name>.opt` with
  `pce_fast_cdbios = "System Card 3 US"`, and put `syscard3u.pce` in `system\`.
  Keep `syscard3.pce` there as well: the module checks for it.

## Input

Keyboard encoders, virtual pads and keymappers are independent layers. Keep one
intentional menu-mapping path and inspect RocketLauncher User Functions for
extra mapper launches. [DS4Windows example](controller-input.md).
Two PS4 pads with DualShock 4 output, HidHide, and pads that press the panel's keys:
[PS4 pads](ps4-pads.md).

RetroArch can accept keyboard and controller bindings together. Explicit `nul`
entries disable a binding rather than restoring autodetect; system configs and
game overrides can replace global hotkeys.
Other emulators read one source and drop the panel while a controller is on:
[panel and controller together](controller-input.md#panel-and-controller-together).

Dolphin's selected device and per-game profile matter. A GameCube mapping needs
explicit keyboard device qualifiers if the selected gamepad is disconnected;
Wii profiles may behave differently. RocketLauncher custom controller profiles
can overwrite global edits on launch. Wii games held sideways load a turned layout
per game: [sideways Wii games](nintendo-wii.md).

For raw-input Supermodel, use distinct numbered mice and real keyboard keys.
AHK profile precedence and gun details are in [light guns](lightgun.md).

MAME's files don't show every key a game uses. `-listxml` counts a game's buttons
but doesn't say which ones it uses, and has no keys; a game's cfg names only the
inputs whose keys differ from the default; and a driver can give an input a key of
its own (`PORT_CODE`: Z, Space, Shift, Alt), which no cfg names and `default.cfg`
can't move, so it can only be moved in that game's own cfg (Tab > Input (this
Machine)). `spindoctor mame-inputs` runs MAME with no window and lists the keys each
game really uses, with the controls on keys the panel doesn't send and keys two
controls share: [commands](commands.md#mame-inputs).

### Emulator hotkeys on panel keys

An emulator hotkey on a key the panel sends, often a player 2 direction or button,
fires in the middle of a game: it freezes, fast-forwards or resets it, or saves or
loads a state. RocketLauncher's exit key reaches the emulator too
([the exit key](#starting-and-closing-games)), so a hotkey on it fires as the game
closes. Check each emulator's hotkeys against the keys the panel sends, and clear or
move the ones that clash; a key nothing sends, such as F15, keeps a hotkey you want.
Edit the files with the emulator closed: many write their settings back when they close.

| Emulator | Hotkeys in | Clashes found on a panel |
|---|---|---|
| RetroArch | The config the module loads; a hotkey with no line there gets RetroArch's factory key | Slow motion, netplay and others on letters: [build configs from the new version's own](#moving-retroarch-wheels-to-a-current-retroarch) |
| DeSmuME | `desmume.ini`, `[Hotkeys]`: Windows key codes, `0` for none, and a `<hotkey> MOD=` line for Shift, Ctrl or Alt | Frame advance on N (`FrameAdvance=78`) froze a game when player 2 pressed up; quick save on I, quick load on P, load slot 9 on Esc |
| SNESGT | `SNESGT.ini`: menu commands in `[key_accelerator_config]` (a `_main` and a `_sub` key each), fast-forward and auto-fire in `[key_function_config]`; DirectInput key codes, `0` for none | Fast-forward on P (`fast_forward_key=25`) as well as pause; Esc shows and hides the menu bar (`switch_menu_main=1`) |
| Hatari | `hatari.cfg`, `[KeyShortcutsWithoutMod]` for keys alone and `[KeyShortcutsWithMod]`; key names, empty for none | Fast-forward on X (`kFastForward`) |
| DuckStation | `settings.ini`, `[Hotkeys]` | A restart chord on a button that alone changes disc: [hotkeys and the shift button](controller-input.md#emulator-hotkeys-and-the-encoders-shift-button) |
| PCSX2 2.x | `inis\PCSX2.ini`, `[Hotkeys]` | Its pause menu on Escape: [PS2 settings](playstation-2.md#settings) |
| Azahar | `user\config\qt-config.ini`, `Shortcuts\...\KeySeq` lines | Leaving full screen on Esc: [3DS screens](nintendo-3ds.md#screens-and-full-screen) |
| Daphne, Singe | `dapinput.ini` | A `0` key slot matches unmapped keys such as volume: `doctor`'s **Daphne keys** check |

## LEDBlinky

| File | Purpose |
|---|---|
| `controls.ini` | Per-emulator/per-ROM control assignments |
| `Colors.ini` | Per-ROM button/admin color names |
| `Color-RGB.ini` | Named RGB intensities, each channel 0–48 |
| `LEDBlinkyControls.xml` | Runtime control map, grouped by emulator |
| `LEDBlinkyInputMap.xml` | Physical controller/port labels and input codes |
| `Settings.ini` | Frontend/game animation, input and speech behavior |

Respect file casing in source/tests even though Windows is case-insensitive.
Generation preserves existing entries unless overwrite is requested and restores
missing saved library entries before synthesizing MAME data.
`ledblinky prune` preserves removed sections in `.spindoctor/ledblinky_library`;
do not delete that library as a cache.

`ledblinky profiles` also reads the community controls data LEDBlinky ships in
`Controls.ini` (curated button counts and names, joystick types). SpinDoctor
finds it in the oldest `controls.ini.<date>_<time>.bak` that holds such data,
beside `Controls.ini` or under `backup_dir`: the backup made the first time
SpinDoctor wrote the file. Keep that backup when clearing old `.bak` files.
`ledblinky prune --apply` copies it into the library when it removes entries,
and `profiles` uses that copy once the backup is gone.

`profiles` decides which buttons light and the keys they answer to. A game's
other settings stay as they are: colors and Exit/Pause lights changed in its
`LEDBlinkyControls.xml` group, an arcade game's voices, and every other line of
its `Controls.ini` and `Colors.ini` entries. Two things still come from elsewhere:
a game's own `Colors.ini` entry sets its colors on an arcade wheel, and the
Favorites, Most Played, and Recently Played groups are copied afresh from each
game's wheel. All three files are checked before the first is written, so a
name that a file's encoding can't hold stops the run with nothing changed, and
a file that turns out to be locked puts the others back.

`ledblinky profiles` can derive emulator/ROM controls and AHK-remapped admin
keys; inspect coverage rather than assuming every emulator has a MAME schema.
Where an emulator's own keys can't be read (PC game launchers, Flash players),
it lights the keys each game's AHK keymapper profile remaps or binds.
LEDBlinky finds a wheel's `<emulator emuname>` section by the wheel name with
spaces as `_`, cut at its last dot (`Nokia N-Gage 2.0` is `Nokia_N-Gage_2`,
`Tiger Game.com` is `Tiger_Game`); game group names keep their dots.
PPSSPP, DuckStation, PCSX2 2.x and Vita3K keys come from their portable
folders (`memstick\PSP\SYSTEM\controls.ini`, `settings.ini`, `inis\PCSX2.ini`,
`config.yml`), and so do EKA2L1's (`bindings\*.yml`), Cxbx-R's (`settings.ini`),
WinUAE's (`Configurations\host\*.uae`) and BigPEmu's (`UserData\BigPEmuConfig.bigpcfg`).
SNESGT (`SNESGT.ini`), Project64's N-Rage (`Config\NRage.ini`) and each Mugen
game's own `data\mugen.cfg` are read too; Mugen `.7z` reads are cached in
`ledblinky_mugen_cfg_cache.json`.
Flycast's keys come from its `mappings\SDL_Keyboard*.cfg` files.
`ledblinky colors brightness` scales the named colors in `Color-RGB.ini`, not
Windows display brightness. Each color becomes that percentage of its original,
which SpinDoctor keeps in `spindoctor-brightness.json` beside the palette, so
`--scale 100` gives back exactly your own colors. Keep that file with the
palette: without it, the colors as they are count as the originals.

`GamePlayLWAFile=<Random>` animates unused game buttons;
`FELWAFile=<Random>` selects frontend animations. `LightFEControls=1` can hold
active menu controls at fixed colors over the animation. Use
`ledblinky patch-settings --help` rather than guessing unrelated settings.
`<Random>` picks only animation files directly in LEDBlinky's `lwa` folder, not
in its subfolders: on a real cabinet 109 random picks never took one of the 19
files moved into `lwa\archive`. Moving a file into a subfolder takes it out of
the rotation without deleting it.

Persistent blinking on one PAC-LED64 can be onboard flash mode, not an animation.
`toolkit reset-button-lights` clears board flash speeds through the compatible
32-bit DLL; it is a live hardware operation.

LEDBlinky looks for its boards once, at start. After a USB drop-out it keeps
writing to what it found then, so a board that came back can stay frozen on
its last colors until LEDBlinky restarts. `toolkit restart-button-lights`
ends LEDBlinky straight away (its quit, `LEDBlinky.exe 2`, would play a random
20-30 s animation first), resets the flash speeds and starts `LEDBlinky.exe 1`.

## LEDBlinky animation files (.lwax)

LWAX is XML: frames have millisecond durations and controller-addressed intensity
(0–48) and state (0/1) data; omitted values persist between frames.
Generated files are **unsigned**, and LEDBlinky plays them as they are. Only
LedBlinky Config checks for a signature: to add one, open the file in LEDBlinky's
Animation Editor and use **Animation → Save As**. Renaming/editing XML does not
sign it.

`ledblinky lwax` offers fade, batch, cute, calibration and flash-check commands
(also on the GUI's LEDBlinky page; how-to in [LED animations](led-animations.md)).
The cute set has **20 smooth patterns and 100 built-in themes**, with
`--color/--color2/--color3` and `--seed` for variants. It uses the example panel's
physical coordinates and rejects unknown controls. Batch includes the cute
themes plus flash-free soft fill/drain alternatives; use its generated index
rather than a fixed total that changes with the library.
Making an animation or the batch again replaces only files that are exactly what
SpinDoctor wrote (`spindoctor-batch.json` in the folder records them). A signed or
changed batch file is left alone, and a single animation is saved as `<name>_2`
instead.

`flash-check` replays raw/signed files including the loop seam and classifies
Smooth, Fast motion, Borderline, Fast blink or Strobe. Scores are not a
photosensitivity certification. Existing batch patterns can intentionally flash.

### Physical button layout

Example panel coordinates, not universal hardware wiring. Position is distinct
from port numbering; the cute generator places the trackball at tier 2.4.

| Tier | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 | 13 | 14 | 15 | 16 | 17 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **Admin** | | | | | | [Left Click](#ctl-left-click) | [Right Click](#ctl-right-click) | [Select](#ctl-select) (`Enter`) | | [Exit](#ctl-exit) (`Escape`) | [Search](#ctl-search) (`/`) | [Pause](#ctl-pause) (`P`) | | | | | |
| **Coin / Start** | [P1 Start](#ctl-p1-start) (`R`) | [P1 Coin](#ctl-p1-coin) (`S`) | | | | | | | | | | | | | [P2 Start](#ctl-p2-start) (`T`) | [P2 Coin](#ctl-p2-coin) (`U`) | |
| **Top** (joystick, B1–4, trackball) | P1 Joystick (`↑↓←→`) | [P1 B1](#ctl-p1-button-1) (`A`) | [P1 B2](#ctl-p1-button-2) (`B`) | [P1 B3](#ctl-p1-button-3) (`C`) | [P1 B4](#ctl-p1-button-4) (`V`) | | | | [Trackball](#ctl-trackball) | | | | P2 Joystick (`N`/`Q`/`M`/`O`) | [P2 B1](#ctl-p2-button-1) (`G`) | [P2 B2](#ctl-p2-button-2) (`H`) | [P2 B3](#ctl-p2-button-3) (`I`) | [P2 B4](#ctl-p2-button-4) (`Y`) |
| **Bottom** (B5–8) | | [P1 B5](#ctl-p1-button-5) (`D`) | [P1 B6](#ctl-p1-button-6) (`E`) | [P1 B7](#ctl-p1-button-7) (`F`) | [P1 B8](#ctl-p1-button-8) (`W`) | | | | | | | | | [P2 B5](#ctl-p2-button-5) (`J`) | [P2 B6](#ctl-p2-button-6) (`K`) | [P2 B7](#ctl-p2-button-7) (`L`) | [P2 B8](#ctl-p2-button-8) (`X`) |

P1 Start/Coin are columns 1/2; P2 Start/Coin are 15/16, not a mirror image.
Joysticks have no LEDs. Verify any new hardware against direct calibration.

### Master control reference

Example pin/key/port assignments below retain the confirmed reference mapping.
`LEDBlinkyInputMap.xml` is the runtime routing source; calibrate before trusting
a label. Earlier maps had a four-way B4–B7 label rotation on both boards,
corrected by one-control-at-a-time calibration. Colors vary by game.

| Physical control | LedBlinky label | Mini-PAC pin | Key sent | PAC-LED64 board:ports | RetroArch action |
|---|---|---|---|---|---|
| <a id="ctl-select"></a>Select | `SELECT` | pin02 | `Enter` | 1 : 4-6 | — |
| <a id="ctl-exit"></a>Exit | `EXIT` | pin03 | `Escape` | 2 : 1-3 | — |
| <a id="ctl-search"></a>Search | `SEARCH` | pin04 | `/` | 2 : 4-6 | — |
| <a id="ctl-pause"></a>Pause | `PAUSE` | pin05 | `P` | 2 : 7-9 | — |
| <a id="ctl-left-click"></a>Left Click | `LMOUSE` | pin43 | Left Click | 1 : 10-12 | — |
| <a id="ctl-right-click"></a>Right Click | `RMOUSE` | pin42 | Right Click | 1 : 7-9 | — |
| <a id="ctl-trackball"></a>Trackball (ball movement) | `TRACKBALL` | — (analog axes) | moves mouse cursor | 1 : 1-3 | — |
| <a id="ctl-p1-joystick-up"></a>P1 Joystick Up | *(no LED)* | pin37 | `↑` | — | `input_player1_up` |
| <a id="ctl-p1-joystick-down"></a>P1 Joystick Down | *(no LED)* | pin36 | `↓` | — | `input_player1_down` |
| <a id="ctl-p1-joystick-left"></a>P1 Joystick Left | *(no LED)* | pin38 | `←` | — | `input_player1_left` |
| <a id="ctl-p1-joystick-right"></a>P1 Joystick Right | *(no LED)* | pin39 | `→` | — | `input_player1_right` |
| <a id="ctl-p1-start"></a>P1 Start | `P1START` | pin25 | `R` | 1 : 16-18 | `input_player1_start` |
| <a id="ctl-p1-coin"></a>P1 Coin | `P1COIN` | pin23 | `S` *(swop key)* | 1 : 13-15 | `input_player1_select` |
| <a id="ctl-p1-button-1"></a>P1 Button 1 | `P1B1` | pin35 | `A` | 1 : 28-30 | `input_player1_b` |
| <a id="ctl-p1-button-2"></a>P1 Button 2 | `P1B2` | pin34 | `B` | 1 : 25-27 | `input_player1_a` |
| <a id="ctl-p1-button-3"></a>P1 Button 3 | `P1B3` | pin33 | `C` | 1 : 22-24 | `input_player1_y` |
| <a id="ctl-p1-button-4"></a>P1 Button 4 | `P1B4` | pin32 | `V` | 1 : 19-21 | — |
| <a id="ctl-p1-button-5"></a>P1 Button 5 | `P1B5` | pin29 | `D` | 1 : 40-42 | `input_player1_x` |
| <a id="ctl-p1-button-6"></a>P1 Button 6 | `P1B6` | pin28 | `E` | 1 : 37-39 | `input_player1_l` |
| <a id="ctl-p1-button-7"></a>P1 Button 7 | `P1B7` | pin27 | `F` | 1 : 34-36 | `input_player1_r` |
| <a id="ctl-p1-button-8"></a>P1 Button 8 | `P1B8` | pin26 | `W` | 1 : 31-33 | — |
| <a id="ctl-p2-joystick-up"></a>P2 Joystick Up | *(no LED)* | pin17 | `N` | — | `input_player2_up` |
| <a id="ctl-p2-joystick-down"></a>P2 Joystick Down | *(no LED)* | pin16 | `Q` | — | `input_player2_down` |
| <a id="ctl-p2-joystick-left"></a>P2 Joystick Left | *(no LED)* | pin18 | `M` | — | `input_player2_left` |
| <a id="ctl-p2-joystick-right"></a>P2 Joystick Right | *(no LED)* | pin19 | `O` | — | `input_player2_right` |
| <a id="ctl-p2-start"></a>P2 Start | `P2START` | pin24 | `T` | 2 : 10-12 | `input_player2_start` |
| <a id="ctl-p2-coin"></a>P2 Coin | `P2COIN` | pin22 | `U` | 2 : 13-15 | `input_player2_select` |
| <a id="ctl-p2-button-1"></a>P2 Button 1 | `P2B1` | pin15 | `G` | 2 : 16-18 | `input_player2_b` |
| <a id="ctl-p2-button-2"></a>P2 Button 2 | `P2B2` | pin14 | `H` | 2 : 19-21 | `input_player2_a` |
| <a id="ctl-p2-button-3"></a>P2 Button 3 | `P2B3` | pin13 | `I` | 2 : 22-24 | `input_player2_y` |
| <a id="ctl-p2-button-4"></a>P2 Button 4 | `P2B4` | pin12 | `Y` | 2 : 25-27 | — |
| <a id="ctl-p2-button-5"></a>P2 Button 5 | `P2B5` | pin09 | `J` | 2 : 28-30 | `input_player2_x` |
| <a id="ctl-p2-button-6"></a>P2 Button 6 | `P2B6` | pin08 | `K` | 2 : 31-33 | `input_player2_l` |
| <a id="ctl-p2-button-7"></a>P2 Button 7 | `P2B7` | pin07 | `L` | 2 : 34-36 | `input_player2_r` |
| <a id="ctl-p2-button-8"></a>P2 Button 8 | `P2B8` | pin06 | `X` | 2 : 37-39 | — |

P1 Coin is the example shift key: Coin+Up/Down controls Windows volume;
Coin+Select sends Tab. Other Coin combinations send nothing, so an emulator hotkey
can't be a Coin chord: [hotkeys and the shift button](controller-input.md#emulator-hotkeys-and-the-encoders-shift-button).
Never infer a different cabinet's keys from this table.
The reference XML files in `docs/reference/` are examples, not auto-installed maps.

## HyperSpin startup/exit orchestration

HyperSpin can run one Startup Program and one Exit Program. Cabinets often use
a Startup Script INI to manage numbered helper lists; keep numbering contiguous.
Its `[Exit] Process_Name_To_Close_N` entries kill helpers, which can leave dead
tray icons. Prefer graceful supported exits where possible. Do not kill the
shared SpinDoctor EXE when other workers may still be active.

The common Startup Script is 32-bit; a batch needing 64-bit PowerShell may need
`%SystemRoot%/Sysnative/WindowsPowerShell/v1.0/powershell.exe` when called by it.
DS4Windows should normally start once at Windows login and survive frontend
exit. Idle tour and the HyperSpin watchdog instead start with HyperSpin and
stop themselves.

See [helpers](standalone-tools.md), [idle tour](idle-tour.md),
[HyperSpin watchdog](hyperspin-watchdog.md) and
[troubleshooting](troubleshooting.md).
