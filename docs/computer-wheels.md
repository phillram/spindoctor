# Home-computer wheels

SpinDoctor doesn't install emulators or supply games. These notes are about home-computer
wheels on a cabinet: keyboard-driven systems that RocketLauncher starts and a
keyboard-encoder panel plays. Checked on Windows 10 with RocketLauncher 1.2 and the emulator
versions each section names: check again after an upgrade, on a copy first.

A computer game often stops at a prompt (`]`, `READY.`, a DOS error) where its owner would
type a command, and nobody types at a panel. So each game has to start by itself: from its
disk, from a command the module types, or from a script. And these emulators read their
joysticks as keys, so a panel usually needs a key file (`Profiles\AHK\<System>.ahk`).

- **Keep a key file's remaps to the emulator's window.** A key file that turns the panel's
  arrows into an emulator's joystick keys (number or numpad keys) acts in every window unless
  it says otherwise, and RocketLauncher's Pause menu then gets those keys instead of the
  arrows. Put the remaps between `#If WinActive("ahk_class <emulator window class>")` and `#If`.
- **An edited module is undone by a module update.** Keep a copy of it. RocketLauncher logs
  "CRC does not match official module" for an edited module; that's harmless.
- AppleWin takes a connected controller as its joystick and then ignores the panel's keys:
  [panel and controller together](controller-input.md#panel-and-controller-together).

## Apple II on AppleWin

Checked with AppleWin 1.32.1.0 and RocketLauncher's AppleWin module 1.6.2, which was written
for AppleWin 1.24. AppleWin keeps its settings in the registry, under
`HKCU\Software\AppleWin\CurrentVersion`.

AppleWin 1.27 reloads a game's disks by file name alone, so a two-disk game whose disks sit
in different folders started with drive 1 empty and stopped at "Apple //e". 1.32 doesn't.

### The About box at every start

AppleWin shows its "About AppleWin" box (the GPL licence) at start until the value `Version`
under `HKCU\Software\AppleWin\CurrentVersion\Configuration` names the running AppleWin's
version. Under RocketLauncher it came up at every start, and while it's open the exit key
doesn't close the game. Set it to the exe's file version (Properties > Details), after every
AppleWin update, before the first game:

```bat
reg add "HKCU\Software\AppleWin\CurrentVersion\Configuration" /v Version /t REG_SZ /d 1.32.1.0 /f
```

### The stock module and AppleWin 1.32

The stock module needs these changes in `Modules\AppleWin\AppleWin.ahk`:

| Step | Stock module | What goes wrong | Change |
|---|---|---|---|
| Start options | `params := " -noreg -no-printscreen-dlg"` | RocketLauncher's Pause menu suspends the emulator, unless the module sets `disableSuspendEmu`. AppleWin has its own low-level keyboard hook, on by default, and while AppleWin is frozen that hook hides the arrows and Enter from the Pause menu; letters and digits still work. | Add `-no-hook-system-key` (AppleWin 1.27.5 and later). AppleWin then can't read Open Apple (left Alt) with Esc, Space or Tab, which is what the hook is for. |
| Disk change (`MultiGame:`) | `KeyUtils.Send(... "F4" : "F3")` | Types the letters F and 3, so AppleWin's disk window never opens and Change Disk does nothing. | `"{F4}"` and `"{F3}"`. The Eamon ProDOS step sends `"F3"` the same way: `"{F3}"`. |
| Disk swap key (`DiskSwap:`) | `KeyUtils.Send("F5")` | The swap key passes through to AppleWin (`~`), which swaps the drives itself; then F and 5 are typed into the game. | Send `{F5}` only when the swap key is another key: `If (A_ThisHotkey != "~F5")`. |
| Eject | Blanks `Last Disk Image 1` and `2` under `Preferences` | AppleWin 1.32 keeps the last disks under `Configuration\Slot 6`, so the previous game's disk stays in drive 2. | Blank the same values under `Configuration\Slot 6`. |
| 800K disks | `-d1` for every image | An 800K 3.5" image (`.2mg`, `.po`) doesn't fit the 5.25" drives, and 1.32 says "Failed to insert floppy disk(s)". | Over 400,000 bytes, `-h1` (and `-h2`) with `-s7-empty-on-exit`: the hard-disk controller in slot 7. Floppy games get `-s7 empty`, so a hard disk left from a force-closed game can't take over the boot. |
| Video mode | Writes the module's 1, 4, 5 or 6 to `Video Emulation` | AppleWin 1.32 numbers its modes differently: 1 is now a darker composite mode, and amber, green and white are 6, 7 and 8. | Write 4 ("Color (TV)", closest to older versions' colour) for 1, and 6, 7, 8 for 4, 5, 6. |

### Games that stop at the BASIC prompt

A DOS 3.3 disk boots to the `]` prompt when its start-up program doesn't start the game. The
disk's catalog shows the game's file and its type: an Applesoft program (`A`) starts with
`RUN <name>`, a binary file (`B`) with `BRUN <name>`. The module types a command per game from
its section in `Modules\AppleWin\AppleWin.ini`:

```ini
[<game>]
Command=BRUN{Space}<FILE>{Space}<NAME>{Enter}
SendCommandDelay=6000
```

- `SendCommandDelay` is how long, in milliseconds, it waits after AppleWin's window appears
  (2000 by default). Give the disk time to boot to the prompt.
- RocketLauncher's `SendCommand` drops plain spaces: write each space as `{Space}`.
  `{Wait:<ms>}` waits inside a command, and keys such as `{Down}` and `{Enter}` press keys, so
  a command can also pick a program from a menu before it types.

## SAM Coupe on SimCoupe

Checked with SimCoupe 1.0 and RocketLauncher's SimCoupe module 1.0.

### Disks that stop on "101 no AUTO* file"

When a SAM Coupe boots a disk, its DOS loads the first file whose name starts with `AUTO`. A
disk whose loader has another name stops on `101 no AUTO* file, 0:1`, where its owner would
type `DIR 1` and `LOAD <n>`. Wheel notes such as "[Type 'load 2' to start game]" are that
workaround, which a panel can't type.

- **Rename the loader** in the disk's directory so its name starts with `AUTO` (names are 10
  characters), and change nothing else on the disk. Check first that the file is a BASIC
  program saved to run from a line: an `AUTO` file without one stops on `0 OK, 0:1` instead.
- **Work on a copy, and keep the original:** the changed image no longer matches its checksum
  in a DAT. Take the note out of the game's entry in the wheel's database and Genre lists.
- Some disks have no `AUTO` file and start from their own boot code: try each disk in
  SimCoupe before changing it.

### Panel

SimCoupe 1.0's joystick settings take Windows game controllers only; it has no keys for them.
The SAM reads joystick 1 as the keys 6 (left), 7 (right), 8 (down), 9 (up) and 0 (fire), and
joystick 2 as 1, 2, 3, 4 and 5. So the panel reaches the SAM's joysticks through a key file
(`Profiles\AHK\MGT Sam Coupe.ahk`, named as the wheel) that sends those keys:

```autohotkey
#If WinActive("ahk_class SimCoupeClass")
Up::9
Down::8
Left::6
Right::7
a::0
#If
```

Player 2's stick and button go to 1 (left), 2 (right), 3 (down), 4 (up) and 5 (fire) the
same way. The arrows then no longer move the SAM's cursor.

## Commodore 64 on WinVICE

Checked with WinVICE 3.0 (`x64.exe`) and RocketLauncher's WinVICE module 2.1.5.

### Two players on the panel

- WinVICE has two joystick keysets, A and B (`KeySet1…` and `KeySet2…` in `vice.ini`, set in
  its joystick settings). Put player 1's stick and button on keyset A, player 2's on keyset B.
- C64 games read player 1 from port 1 or port 2, most from port 2. The module puts keyset A on
  the port the game's `DefaultJoyPort` names and keyset B on the other (`JoyDevice1` and
  `JoyDevice2` in `vice.ini`: 2 is keyset A, 3 keyset B), from
  `Modules\WinVICE\Commodore 64.ini` (1 when a game has no value):

  ```ini
  [<game>]
  DefaultJoyPort = 2
  ```

- **Players come out swapped** in a game whose `DefaultJoyPort` is wrong: set it the other
  way. `DisableAutoControllerSwapping=true` under `[Settings]` turns this step off.

### Keys that can't type

- WinVICE keeps a keyset's keys away from the C64's keyboard: while the keysets are on, the
  letters they use don't type. A game that asks a question before it starts (Y/N) can't get
  those letters from the panel.
- Give the answers to other panel buttons in WinVICE's key map, `C64\win_sym.vkm`. A line is
  `<key code> <row> <column> <shift flag>`, the row and column of the key on the C64's
  keyboard. These make the panel's V type Y and its W type N:

  ```text
  47 3 1 8               /*            V -> Y            */
  17 4 7 8               /*            W -> N            */
  ```

- Games played on the keyboard (text adventures, typing games) are better on a second
  WinVICE copy in its own folder, with the keysets off (`KeySetEnable=0` in its `vice.ini`)
  and its own emulator entry ([two builds side by side](xbox.md#two-builds-side-by-side)),
  picked per game with `Emulator=` in `Settings\Commodore 64\Games.ini`.

### Disks with their own fast loader

The module starts C64 disks on VICE's virtual drive (`DriveTrueEmulation=0`, with VICE's
device traps on, `VirtualDevices=1` in `vice.ini`). That loads fast but can't run code inside
the 1541. A game's `TrueDriveEmulation = true` in `Commodore 64.ini` makes the module turn
true drive emulation on for that game.

- Some disks need more. A loader that resets the drive, reads half tracks and copies its own
  code into the 1541 (`M-W`, `M-E`) fails on the virtual drive: `vice.log` says
  `VDriveCommand: ERR = 74, DRIVE NOT READY`, and the game drops to `READY.`. With true drive
  emulation and the traps still on, VICE 3.0's drive dropped one of the loader's buffers and
  the 1541's CPU jammed ("VICE CPU JAM"). With `VirtualDevices=0` as well, it loaded.
- **Turn the traps off for those games only.** Games on the virtual drive need the traps to
  read their disks at all.
- `vice.ini` is shared by every game, and the stock module doesn't write `VirtualDevices`, so
  the module has to write it before each start: 0 for those games, 1 for the rest. Checked on
  a real cabinet with one such disk.

## MESS and MAME: a script at start

MAME and MESS run a Lua script after start with `-autoboot_script <file>.lua` (and
`-autoboot_delay <seconds>`). It suits a game that waits for something nobody presses at a
panel, such as a cartridge that stays black until the console's Reset is pressed, as on the
real machine (Bally Astrocade's I.C.B.M. Attack, for one). RocketLauncher's MESS module
already types a command at start the same way for the Acorn Electron (`-autoboot_command`).

- **The script runs again after every reset** of the emulated machine, its own soft resets
  included. A script that presses Reset therefore resets the game again and again (every 2 s
  with `-autoboot_delay 2`). Guard it: the script's variables survive the reset.

  ```lua
  if not reset_done then
    reset_done = true
    manager:machine():soft_reset()
  end
  ```

- RocketLauncher's MESS module takes a game's own options from `Modules\MESS\MESS.ini` (or
  `Modules\MESS\<System>.ini`):

  ```ini
  [<game>]
  Parameters=-autoboot_delay 2 -autoboot_script <file>.lua
  ```

  A game's `Parameters` replaces its system's `Parameters`, so repeat any the system's
  section sets (`StaticParameters` is added to every game). The module starts MESS in the
  emulator's folder: put the script there and give its name only.
- Checked with MESS 0.160 and RocketLauncher's MESS module 2.3.7 on a real cabinet.

## Camputers Lynx on Jynx

Checked with Jynx 1.0.7 and RocketLauncher's Jynx module 1.0.2.

### The 96K model

Jynx has no command-line switch for the Lynx model. It reads the model only from its
settings file (`%LOCALAPPDATA%\JynxEmulator\JynxEmulatorSettings.config`), and with none every
game runs on the Lynx 48K. Games for the 96K then fail: "NOT YET IMPLEMENTED in line …",
"Out of Memory in line …", or a blank screen.

Write a settings file before each start, outside the cabinet's folders (the temp folder will
do), and start Jynx with it:

```text
Jynx-Windows-64bit.exe --games --settings "<settings file>" --run "<tape>"
```

```text
FileVersion 4
MachineType 1
RenderStyle 1
SoundEnable 1
FullScreenEnable 0
CyclesPerTimeslice 70000
TapeSounds 0
RemExtensions 0
MaxSpeedCassette 1
MaxSpeedConsole 0
MaxSpeedAlways 0
ColourSet 0
```

- `MachineType 1` is the Lynx 96K, `0` the 48K: for example 1 when the game's name has
  "(96K)" in it.
- Jynx ignores a settings file it doesn't like, so keep every line, in this order: these are
  Jynx 1.0.7's own defaults, with sound on. CRLF line ends, no byte-order mark.
- Written afresh each time, the file also keeps settings saved by hand from changing how the
  wheel starts.

### RUN only for BASIC tapes

The module types RUN and Enter 6 s after every start, which BASIC tapes need: they load and
wait. A machine-code tape starts by itself, and the typed keys land in the game, often as the
answer to its first question. A Lynx tape starts with its name in quotes and then `B` (BASIC)
or `M` (machine code), so a module can read the tape's first bytes and type RUN only when
there's no `M`.

## Sharp X68000 on XM6 TypeG

Checked with XM6 TypeG 3.13 and RocketLauncher's XM6 module 2.1.2. Some X68000 wheels' games
are XM6 save states (`.XM6`), each a game already loaded from its disks.

### Save states bring their own settings

- **A save state holds a copy of XM6's settings** and uses it over `xm6g.ini` when it loads:
  window or full screen (with its own full-screen mode, 800x600 for one), the status bar,
  and the joystick ports. So `xm6g.ini` and the module's full-screen setting don't hold for
  these games.
- **Set the screen after the state has loaded:** wait until XM6's title names the state's
  file, turn off the status bar, title bar and menu bar with XM6's own menu commands (below),
  set the stretch, then place the window (full screen, or a bezel's screen area).
- **A port change in `xm6g.ini` doesn't reach the states.** Each state's own copy has to
  change too. In XM6 TypeG 3.13's states the settings block starts with a space and the text
  `DNENIAM GFC`; counted from that space, the port 1 and port 2 types are at +104 and +108 and
  their devices at +112 and +116, as 4-byte numbers. A state saved later keeps the settings
  XM6 had then.
- If the wheel came with per-game user functions
  (`Lib\User Functions\Sharp X68000\<game>.ahk`) that start a helper pressing Alt+Enter after
  2 s, take them out once the module places the window: they flip XM6 into or out of full
  screen.

### Save states keep their disks' paths

- **A state holds its disks' paths, not the disks.** A state saved on another PC or drive
  loads with empty drives: the first stage plays from memory, and the game stops where it next
  reads its disk.
- Each path is a fixed 260-byte field, zero-padded: search the state for the old path. A
  hard-disk path is saved 3 times. Point them at the same disk image in its new place: a state
  can't take a different disk, because its memory holds that disk's file table.
- **Keep a state's disks** in place, even when they aren't on the wheel themselves. They look
  like files no game uses.

### The panel: JoyKey Mode

- XM6's keyboard joystick, JoyKey, reads the arrows as the stick and Z, X, A and S as its
  buttons (fixed). There is only one. Make it joystick 1's device (`Device1=1` under
  `[Joystick]` in `xm6g.ini`, and in each state).
- **Tools > JoyKey Mode turns it on.** It was off at every start on a real cabinet, and XM6
  didn't save it, so the module turns it on once the game has loaded:

  ```autohotkey
  PostMessage, 0x111, 40192,,, XM6 TypeG ahk_class AfxFrameOrView110	; Tools > JoyKey Mode
  ```

- While JoyKey Mode is on, the arrows, Z, X, A and S no longer reach the X68000's keyboard.
  Remap the panel's buttons to Z and X in a key file only XM6 games load,
  `Profiles\AHK\Sharp X68000\XM6 TypeG.ahk` (named as the emulator entry), inside
  `#If WinActive("ahk_exe xm6g.exe")`. A second player needs a pad: there is no second
  keyboard joystick.
- **Port types:** a Cyberstick (digital) port with nothing on it reports every direction
  held, so a game that reads both ports sees the stick held every way and doesn't move. Use
  plain 2-button ATARI ports (`Port1=1`, `Port2=1`) unless a game needs a Cyberstick.
- **Mouse games:** Tools > Mouse Mode (40191) makes the PC's mouse or trackball the X68000
  mouse. XM6 turns it off whenever it loses the focus (RocketLauncher's Pause menu, for one)
  and never back on. While it's on, XM6 hides the Windows pointer over its window, so a module
  can send 40191 again when the pointer shows over XM6 while XM6 is in front.
- XM6 runs one copy at a time, even renamed: close it before testing a copy.

### XM6 menu commands

Send them with `PostMessage, 0x111, <command>,,, ahk_class AfxFrameOrView110`. The View and
Tools items other than Stretch are toggles: check their state first (the status bar control,
the window's style, its menu).

| Command | Menu item |
|---|---|
| 40020 | Open a disk in floppy drive 0 |
| 40050 | Open a disk in floppy drive 1 |
| 40177 | View > Caption (title bar) |
| 40178 | View > Menu Bar |
| 40179 | View > Status Bar |
| 40184 | View > Stretch > 1.8X |
| 40186 | View > Full Screen (Alt+Enter) |
| 40191 | Tools > Mouse Mode |
| 40192 | Tools > JoyKey Mode |
