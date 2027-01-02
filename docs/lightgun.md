# Light guns

SpinDoctor finds Sinden's software and DemulShooter, and adds commands to
RocketLauncher's settings that start and stop DemulShooter. It does not install
drivers, set up Sinden's software, calibrate guns, or configure emulator inputs.
Use **GUI → Lightgun**, or:

```text
spindoctor lightgun detect
spindoctor lightgun detect --apply
spindoctor lightgun audit
spindoctor lightgun configure --system "Sega Naomi"
```

![The Lightgun page](screenshots/11-lightgun.png)

Detection with Apply marks the systems it finds wired as light-gun systems in
SpinDoctor's own settings. Configuration previews until `--apply`.

DemulShooter is taken from `demulshooter_path`, then from `DemulShooter_Path` in
RocketLauncher's own settings, then from a search of the HyperSpin,
RocketLauncher, and emulators folders, Program Files, and your local programs.
If yours is somewhere else, set it with
`spindoctor config set demulshooter_path <path to DemulShooter.exe>`. Sinden's
software is recognized by `Lightgun.exe` beside its config, not by a folder name;
it is only reported, so nothing is lost when it is in a folder that isn't
searched.

Setting the guns up is done by hand, outside SpinDoctor. From
[Sinden on Windows](#sinden-on-windows) on, this page is what a real two-gun
Sinden cabinet needed, written for any cabinet: players, Sinden's settings, the
emulators and RocketLauncher.

## Wiring a new system

The system must already have RocketLauncher settings:
`Settings/<System>/Emulators.ini` (`[ROMS]`) or flat
`Settings/<System>.ini` (`[Settings]`). Configuration writes
`Pre_Launch_App`/`Post_Launch_App`, not module AHK files.

> **Not confirmed:** neither key is in RocketLauncher's published list of
> settings, and we haven't confirmed that RocketLauncher reads them. Check that
> DemulShooter starts with a game before you rely on them. Where the module has
> RocketLauncher's own DemulShooter switch, use that instead:
> [RocketLauncher wiring](#rocketlauncher-wiring-for-gun-wheels).

Each key holds one command, so a command already there, DemulShooter's or
another program's, is replaced. The preview names it. `--apply` copies the INI
to a `.bak` before every change while `backup_before_modify` is on, also when
it only adds lines, and
`spindoctor backup sidecar restore` puts it back. A program you still need has
to start some other way, such as from a User Functions file.

| System name contains | Default DemulShooter target |
|---|---|
| Naomi / Atomiswave | `demul07a` |
| Model 2 | `model2` |
| Flycast | `flycast` |
| Chihiro / Lindbergh | `chihiro` / `lindbergh` |
| Triforce | `dolphin5` |
| Ringedge / Global VR | `ringedge2` / `globalvr` |
| MAME / Model 3 / Dreamcast | none: no hook is written |

DemulShooter accepts only its own target list and exits on any other
`-target`:

- `DemulShooter.exe`: `arcadepc`, `chihiro`, `coastal`, `demul057`, `demul058`,
  `demul07a`, `dolphin5`, `es4`, `gamewax`, `globalvr`, `konami`, `lindbergh`,
  `model2`, `ppmarket`, `rawthrill`, `ringedge2`, `ringwide`, `ttx`, `windows`
- `DemulShooterX64.exe`: `alls`, `arcadepc`, `es3`, `flycast`, `rpcs3`,
  `rawthrill`, `seganu`, `windows`

A release has both programs in one folder, and `configure` picks the one that
accepts the target. `doctor` warns about a target in neither list.

DemulShooter has no MAME or Supermodel target: both emulators read every gun
themselves through raw input. For guns that act as mice, MAME needs
`lightgun 1`, `lightgun_device mouse` and `multimouse 1` in `mame.ini`, and
`mapdevice` lines in a `ctrlr` file to bind each gun to a player; Supermodel
needs `rawinput` and numbered mouse bindings (see Model 3 below). Its Demul and
Flycast targets run Naomi and Atomiswave games, not Dreamcast ones: Flycast
emulates the Dreamcast light gun itself (port device Light Gun, and Use Raw
Input for two guns). For these systems `configure` says so and changes nothing,
and `doctor` warns about a hook with `-target=mame`, `supermodel` or `dolphin`
from older releases.

Override with `--target`. `--extra-args` adds to the default arguments:
`-noresize`, or `demulshooter_extra_args` when you set it. DemulShooter uses `-target=value`,
not `-target value`; reconfigure hooks from releases that wrote the latter.
No per-game `-rom=` is generated, and DemulShooter exits at start without one
for every target except `dolphin5`. For those, use RocketLauncher's own
per-game DemulShooter support.

## Auditing and reverting

Detect and audit name a system whose settings they can't read and check the
rest; `detect --apply` then exits with 1.

Audit recognizes direct `Run`/`RunWait` startup in applicable RocketLauncher
User Functions: system, game and emulator files, including `Games.ini` emulator
overrides. Comments, teardown commands and indirect helper scripts do not prove
startup. `Global.ahk` is not inspected. Partial emulator/game coverage is reported
as partial, not system-wide success. Audit and `doctor` also recognize
RocketLauncher's own DemulShooter switch (`DemulShooterEnabled` in the module's
INI).

Do not add INI hooks on top of working User Functions: that can start the gun
software twice. Inspect teardown too if DemulShooter survives game exit.

To revert, close RocketLauncherUI and restore/remove only the DemulShooter
hook values, preserving unrelated hooks. Also inspect User Functions and native
DemulShooter settings. Clearing SpinDoctor's `lightgun` flag only changes
tracking, not live wiring.

## Sinden on Windows

Windows 10 runs Sinden guns with its own drivers; no Sinden driver is needed.
Each gun is two USB devices behind a small hub inside the gun:

| Part | USB ID | Windows lists it as |
|---|---|---|
| Gun | VID `16C0`, PID by firmware color: `0F01` blue, `0F02` red, `0F38` black, `0F39` player 2 | "USB Serial Device (COMn)", plus an HID mouse and an HID keyboard |
| Camera | VID `16D0` | a camera named `SindenCam…` |

- **COM ports.** Sinden's settings pick a gun by its firmware (USB ID), not by
  COM number. The gun reports a serial number, so on a real cabinet Windows kept
  each gun's COM number and device paths when the gun moved to the other USB
  port; only the camera got a new entry for each port. If a game uses the COM
  number a gun was given, move the gun to another one in Device Manager (Ports →
  the gun → Port Settings → Advanced).
- **Camera privacy.** `Lightgun.exe` reads the camera like any desktop program.
  With **Settings → Privacy → Camera → Allow desktop apps to access your
  camera** off, it finds no gun, though Device Manager lists every part.

## Player 1 and player 2

Sinden's software decides which gun is gun A (player 1) and which is gun B, but
each emulator binds a gun by its own name for the device. They all have to
agree, and the emulators' names have to be right on this PC.

### Gun A and gun B in Sinden 2.08

Sinden 2.08 runs both guns from one `Lightgun.exe` and one
`Lightgun.exe.config`. `comboLightgunAType` picks gun A and `comboLightgunBType`
gun B:

| Value | Gun |
|---|---|
| 0 | None |
| 1 | Black/Gray firmware (PID `0F38`) |
| 2 | Blue (`0F01`) |
| 3 | Red (`0F02`) |
| 4 | Player 2 (`0F39`) |
| 5 | Auto |

- **Auto goes by firmware color** (black is A, player 2 is B), not by which gun
  was plugged in first. A number wins over Auto: `A = 4`, `B = 1` swaps the
  players. Two guns with the same firmware share one USB ID, so these settings
  can't tell them apart.
- **Gun B = None for one-cursor games.** Where the game aims with the one
  Windows cursor (DuckStation's GunCon, for one), two running guns fight over
  it. With gun B set to 0 the second gun sends nothing.
- Gun A's buttons are the config's plain keys, gun B's the same keys ending in
  `B` (`cbButtonTrigger`, `cbButtonTriggerB`).

### Emulators bind a gun by device

| Program | Setting | Names the gun by |
|---|---|---|
| MAME | `<mapdevice device="PID_0F38" controller="GUNCODE_7" />` in a `ctrlr` file, then `P1_LIGHTGUN_X` on `GUNCODE_7_XAXIS` in `cfg\default.cfg` ([MAME](#mame)) | USB product ID |
| DemulShooter | `P1DeviceName` / `P2DeviceName` in its `config.ini` | raw-input device path |
| PCSX2 1.6, nuvee GunCon 2 plugin | `GUID` in `nuvee_ps2_usb_guncon1.ini` / `nuvee_ps2_usb_guncon2.ini` | raw-input device path |
| Supermodel (raw input) | `MOUSEn_…` in `Supermodel.ini` | its own mouse number ([Model 3](#two-guns-model-3-and-sinden)) |

A raw-input device path is the gun's mouse, such as
`\\?\HID#VID_16C0&PID_0F38&MI_02&Col02#…#{378de44c-56ef-11d1-bc8c-00a0c91405dd}`.
Windows makes the middle part on each PC: a path copied from another PC or an
older Windows install matches nothing, and that player has no gun. An empty
`P2DeviceName` does the same to player 2. To swap the players, change Sinden's
A and B and every one of these.

### Players by plug order

A small script run at each launch can make the first gun plugged in player 1,
whichever firmware it has, and a gun plugged in alone player 1 too. Start it
from the gun wheel's User Functions (`InitUserFeatures`), which RocketLauncher
runs before the emulator or any Sinden program starts. It:

1. lists the Sinden guns present and the order Windows saw them arrive in (each
   device's `DEVPKEY_Device_LastArrivalDate`);
2. sets `comboLightgunAType` / `BType`, with B = None for one gun or a
   one-cursor game;
3. rewrites MAME's `mapdevice` lines, DemulShooter's device names and the PCSX2
   GUIDs (in every per-game copy of those files) to match, reading each gun's
   device path fresh.

When it rewrites lines such as `P2DeviceName = `, match the spaces with
`[ \t]*`, not `\s*`: with an empty value `\s*` runs on into the next line. On a
real cabinet that left a gun's device path on a line of its own, and the game
had no gun. With both guns plugged in when Windows starts, the order Windows
finds them in counts; on a real cabinet it was the same for the same USB ports.
To make the other gun player 1, unplug and replug the first.

## Sinden settings

Sinden's program keeps its settings in `Lightgun.exe.config` beside
`Lightgun.exe`; the setting names below are that file's keys. Edit the file
only while the program is closed.

### Testing on the desktop

- **One gun at a time.** On the desktop both guns move the one Windows cursor,
  and the idle gun pulls it away. Run one gun (gun B = None) or unplug the other.
- **Show the border first** (Alt+B, [below](#the-border)). Without it the camera
  can't find the screen and the cursor jumps.
- **Close the copy you tested with before starting a game.** Otherwise the
  launch starts a second one.

### Calibration

With `chkEnableCalibration=1`, hold the gun's D-pad Left for 3 s: the pointer
jumps to the middle of the screen; shoot it. With
`chkAutosaveCalibrationOnLightgun=1` the calibration is saved on the gun itself,
so it goes where the gun goes.

### The border

The camera finds the screen by a white border around it. Sinden's program draws
one over everything else on the screen:

- **Alt+B** (`cbBorderKey=2`, `cbBorderKeyMod=1`) shows it. With
  `chkCycle43Border=1` each press steps off → full screen → 4:3 → off, so a 4:3
  game needs two presses. On a real cabinet 2.08 started with the border off.
- **Emulators that draw no border of their own** (DuckStation, Mesen) need
  Alt+B sent once the game's window is up. A launch script can wait for the
  window, then send it.
- **Exclusive full screen covers it.** Supermodel r458's full screen is
  exclusive (SDL 1.2) and it has no borderless mode, so the border never showed
  over it. A borderless full screen, as in DuckStation, shows it.
- **MAME** draws its own: per-game Sinden artwork in `artwork\<set>\`, a layout
  view that frames the game in white. A MAME gun game without that artwork has
  no border.
- **ReShade's `Border.fx`** draws the border inside the game's own picture, so
  it works in exclusive full screen too. Install the ReShade that matches the
  emulator's graphics API and bitness beside it (Supermodel r458: 64-bit
  ReShade as `opengl32.dll`). ReShade shows a banner over the game whenever a
  newer ReShade is out; on a real cabinet neither 4.9.1 nor 6.8.0 had a setting
  to stop it, so use the newest.

### Recoil

How Sinden 2.08 uses its recoil settings:

- **Single shot** (`radTriggerRecoilNormal=1`) kicks once per pull, at
  `trkRecoilStrength` × 10. **Automatic** (`radTriggerRecoilRepeat=1`) pulses
  while the trigger is held: each pulse is `trkRecoilSlider` long, with
  `trkDelayBetweenPulses` between them.
- **Automatic suits games whose standard weapon keeps firing** while the trigger
  is held. Games where only a pick-up weapon does are Single.
- With `chkToggleRecoil=1`, holding the D-pad Up for 5 s on the gun steps off /
  single / automatic until the program is started again.
- **Every gun gets the same settings.** 2.08 sends them to each gun it runs. A
  gun set to None gets none and still kicks from its own firmware, in the mode
  it was last given, so firmware recoil doesn't prove a gun is set up.
- **No recoil per game by itself.** `RecoilOutputsGamesList.ini` is read only
  when recoil comes from MAME's or DemulShooter's outputs
  (`chkAutoStartRecoilOutputs`, marked experimental). For a mode per game, write
  `radTriggerRecoilNormal` / `radTriggerRecoilRepeat` into the config before the
  program starts.

### Gun buttons

Each button holds a number: `cbButton<Button>` for gun A, `cbButton<Button>B`
for gun B, and an `…Offscreen` value of each for shots off the screen. 1.x and
2.08 use the same numbers.

| Value | Sends |
|---|---|
| 0 | nothing |
| 1, 2, 3 | left, middle, right mouse button |
| 7 | Alt+B (border) |
| 8–17 | `0`–`9` |
| 18–43 | `a`–`z` |
| 44–69 | `A`–`Z` |
| 70, 71, 72, 73 | Return, Space, Escape, Tab |
| 74, 75, 76, 77 | Up, Down, Left, Right |

- A letter arrives as the plain key, so buttons set to the panel's Coin and
  Start keys work wherever the panel does. If the wheel remaps keys, bind
  emulators to the key the remap sends
  ([Model 3](#two-guns-model-3-and-sinden)).
- A trigger off-screen value of 3 (right button) is what MAME's
  `offscreen_reload` and DuckStation's `ButtonShootOffscreen` take as a reload.

## Moving from Sinden 1.x to 2.08

2.08 replaces 1.x's one copy per gun with one program for both. On a real
cabinet it ran guns still on their 1.x-era (2022) firmware without flashing
them, and held about half as much shake as 1.08 when the gun was kept still.

- **One program for both guns.** 1.x ran one copy per gun, each choosing its gun
  with `SelectedLightgun`. 2.08 runs both from one config. A 1.x config keeps
  153 of its 155 keys in 2.08; only Anti Jitter (`chkAntiJitter`, `txtJitter`)
  is gone.
- **Scripts written for 1.x don't reach 2.08.** Launch scripts that start a P1
  and a P2 copy, or game launchers that edit the 1.x config for one game, change
  nothing in 2.08: write those button changes into 2.08's config before it
  starts. A launcher that looks for the 1.x files once they're gone stops with
  "File not found. Aborting.". Close any 1.x copy that still starts: a COM port
  opens for one program at a time.
- **`BlueToothIssue=1`** is Sinden's workaround for the program hanging with
  some Bluetooth devices connected. On a real cabinet with two Bluetooth pads,
  `0` ran fine.
- Sinden's changelog also lists fixes for finding guns after a Windows update
  (2.7b) and for starting the program from AutoHotkey (2.8d).
- 2.08 uses more processor time: about one core for two guns on a real cabinet,
  against about 9% for each 1.x copy.

### Anti Jitter in 1.x makes MAME's crosshair flash

In 1.x (2022 builds), Anti Jitter (`chkAntiJitter=1`) reports the gun as off the
screen (0,0) whenever it moves only a little. MAME's crosshair then jumps to the
corner and back, most when the gun is held still. On a real cabinet 47% of the
gun's reports were off the screen with it on and 4% with it off; a higher
`txtJitter` was worse, and MAME's crosshair and vsync options changed nothing.
Set `chkAntiJitter=0` for every gun, or move to 2.08.

## MAME

MAME takes the Sinden guns as light guns through their mice (`lightgun 1`,
`lightgun_device mouse` in `mame.ini`). Player 1's crosshair is blue and player
2's red: a quick check that the players are right.

- **Bind the guns by device** in a `ctrlr` file (`ctrlr <name>` in `mame.ini`,
  `ctrlr\<name>.cfg`) with `mapdevice`, as in [the table](#emulators-bind-a-gun-by-device).
- **MAME saves an unplugged gun's binds empty.** When a game runs with a gun (or
  pad) unplugged, MAME drops every bind that names the missing device and saves
  that when the game ends. On a real cabinet one game played with one gun wiped
  player 2's gun from `cfg\default.cfg`, so from every game on the wheel. MAME
  never writes the `ctrlr` file, so its `mapdevice` lines stay; the port binds in
  `default.cfg` don't. Keep a copy of the gun lines and put them back before a
  launch (a launch script can), or check `default.cfg` after playing with one
  gun.
- **Reload by shooting off the screen** needs `offscreen_reload 1`: MAME then
  takes the gun's second button (Sinden's off-screen trigger) as "off the
  screen and fire". Set it per game in `<set>.ini`. MAME reads those from
  `inipath`; with `inipath` blank in `mame.ini`, that is MAME's own folder,
  beside `mame64.exe`, not an `ini` folder.

## Two guns: Model 3 and Sinden

Supermodel needs `rawinput`, distinct numbered mouse bindings for both guns,
and correct current device numbers. The RocketLauncher module's
`InputSystem` setting wins over `Supermodel.ini`. Unnumbered `MOUSE_` bindings
accept any mouse, and device order can change after USB/Bluetooth changes.
`Crosshairs=3` shows both.

Supermodel counts mice in the reverse of Windows' raw-input device list
(`GetRawInputDeviceList`), leaving out Remote Desktop's (`Root#RDP_…`). A
keyboard encoder's mouse input and a Bluetooth mouse count too, so
the guns' numbers change with the hardware: work them out at each launch rather
than writing them once. A number past the last mouse reads nothing, and `NONE`
may stand in a list for a gun that isn't plugged in. Alt+I steps through the
crosshair options while a game runs.

Check `InputServiceA`/`B` and `InputTestA`/`B` too: on a key that a gun or the
panel sends for Coin or Start (or that a remap turns it into), that button opens
the service or test menu. Supermodel r458's full screen hides Sinden's border:
see [the border](#the-border).

Raw input ignores software-sent keys. Bind Coin/Start to the real keys sent by
your panel/guns, not an AHK remap. For other emulators using remaps, bind to the
**resulting** key: with `r::1`, the emulator receives 1, not R.

RocketLauncher's AHK profile precedence is game, emulator, system, `_Default`.
A matching emulator profile with no remaps can disable an unwanted inherited map.

Run both Sinden guns for a two-player game. Recoil settings apply to every gun
the software runs; Lightgun B's filled single-shot strength can override the
main strength for both. Firmware recoil alone does not prove a gun is configured.

## PlayStation: DuckStation and PCSX2 1.6

PlayStation and PlayStation 2 gun games use Namco's GunCon.

- **DuckStation** takes it as `[Controller1]` `Type = NamcoGunCon`, with
  `ButtonTrigger = Mouse/Button1`, `ButtonShootOffscreen = Mouse/Button2`
  (reload) and A and B on keys. The 2021 build used on a real cabinet aims its
  GunCon with the one Windows cursor, so PlayStation gun games are one-gun there:
  set Sinden's gun B to None. Its full screen is a borderless window, so
  Sinden's border shows once it is sent.
- **PCSX2 1.6 with the nuvee GunCon 2 plugin** names each gun by its `GUID`
  ([above](#emulators-bind-a-gun-by-device)), and player 2's GunCon needs
  `PORT2 = 1` in `nuvee_ps2_usb_main.ini`. RocketLauncher's PCSX2 module (for
  1.x) starts PCSX2 with `--cfgpath=<folder>\<game>` when its `cfgpath` folder
  (by default `Game Configs` in the emulator's folder) holds a folder named after
  the game. PCSX2 then reads all its settings from there, the plugin's too, and
  a change in `inis\` does nothing for that game. The module logs the folder it
  used ("Setting PCSX2's config path to …"). Such a copy can stay beside PCSX2 2.x
  ([moving from 1.x](playstation-2.md#moving-from-pcsx2-1x)).

## NES: Mesen

Mesen 0.9.9 in full screen shows its menu bar whenever the cursor is in the top
30 pixels of the screen, and its "Automatically hide menu bar" option doesn't
change that. A gun aimed high opens the menu, which then takes the shot. Keep
the cursor out of that strip while Mesen runs: on a real cabinet a small helper
started with the game held it at 32 pixels or lower with Windows' `ClipCursor`,
and let it go when Mesen closed.

## SNES Super Scope games

Snes9x starts turbo off; `Key:ScopeTurbo` toggles it. If a game needs turbo at
startup, send that key once after load from its User Functions `PostLoad()`.
Use automatic recoil for sustained fire. Edit `snes9x.conf` only while closed.

## RocketLauncher wiring for gun wheels

Most gun cabinets start the gun software from RocketLauncher's User Functions
and modules rather than from SpinDoctor's hooks. These are the traps a real
cabinet's gun wheel ran into.

- **One `Rom_Path` for several systems.** RocketLauncher takes a game from the
  first `Rom_Path` folder holding a file with its name and one of the emulator's
  extensions (`<folder>\<name>.<ext>`, then `<folder>\<name>\<name>.<ext>`).
  MAME's folder has zips with the same names as many Model 2 and Model 3 games,
  so list those systems' folders before MAME's, or their emulators get MAME's
  file.
- **Demul games started from a `.bat` through PCLauncher.** Set `AppWaitExe` to
  the program the `.bat` really starts (a modified Demul build has its own exe
  name). Waiting for another name, RocketLauncher shows an error after about
  15 s, and the box can take the keyboard, so Coin and Start do nothing.
  `HideConsole=true` keeps the `.bat`'s console window off the game. A `.bat`
  skips RocketLauncher's Demul module, so `Demul.ini`'s ROM folders aren't
  updated for you, the `.bat` has to start DemulShooter itself, and
  RocketLauncher closes only `AppWaitExe` at the end. Close anything else in
  the wheel's `StopUserFeatures`: DemulShooter, and the `demul.exe` that a
  modified build's launcher starts, which otherwise keeps running behind the
  wheel.
- **Through the Demul module,** use its own DemulShooter support:
  `DemulShooterEnabled=true` in the game's section of the module's INI (or
  `[Settings]` for all its games), with DemulShooter's path in
  `Settings\RocketLauncher.ini` as `DemulShooter_Path` under `[DemulShooter]`.
  The module (v0.7) starts it with `-target=demul07a -rom=<game> -noresize` for
  every game but Dreamcast ones and closes it when the game ends; don't add a
  hook of your own on top.
- **A `Run` that fails skips what follows it.** In User Functions (AutoHotkey
  1.1), a `Run` whose program is missing shows an error and abandons the rest of
  that function. In `StopUserFeatures` that skips the teardown after it, and the
  gun software or DemulShooter keeps running into the next game. Close the gun
  programs first, or add `UseErrorLevel` to such a `Run`. `doctor`'s **User
  Functions** check lists `Run` lines whose program is missing.
