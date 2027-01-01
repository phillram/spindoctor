# Multi-disc games

SpinDoctor doesn't install emulators or supply games. These notes are about listing a game
that came on several discs (or disks, sides or tapes) once on a wheel, and changing discs
from the cabinet. Checked on Windows 10 with RocketLauncher 1.2.0.1, DuckStation v0.1-12640,
RetroArch 1.22.2 (Genesis Plus GX and PicoDrive 2.05), SSF 0.12 beta R3 and chdman 0.156 and
0.194: check again after an upgrade, on a copy first.

From one wheel entry, a game reaches its other discs in one of two ways:

- **RocketLauncher's Pause menu** offers Change Disc and runs the module's disc step:
  [Change Disc](#change-disc-in-rocketlaunchers-pause-menu).
- **The emulator's own playlist** (`.m3u`), with its disc hotkeys or automatic disc change:
  [DuckStation](#playstation-on-duckstation), [RetroArch's Sega CD cores](#sega-cd-on-retroarch).

Flycast has no playlist or disc hotkey; a module can drive its disc menu instead:
[Dreamcast multi-disc games](sega-dreamcast-naomi.md#multi-disc-games).

## One wheel entry per game

- **Keep the entry of the disc the game boots from,** usually Disc 1 (a few computer games
  boot from a later disk, named like `(Disk 3 (Boot))`). Keep its `name`, so its media, play
  statistics and RocketLauncher's disc list stay, and drop the disc words from its
  `<description>`, so the wheel shows the title alone.
- **Take the later discs' entries off** the wheel's list and every list that names them
  (genre lists, favorites). Their files stay in `Rom_Path`: the game reads them from there.
- **Keep one entry per disc where the discs start separately:** a disc picked at power-on (a
  second scenario), a compilation, or a disk side that is a game of its own. A disc change
  helps only where the game asks for its next disc, as on the console. A running game can't
  move to a disc that has to be started from power-on: in DuckStation the picture went black.
- **Prove each wheel once on screen,** in the emulator's own disc menu or log. RocketLauncher's
  menu closes without an error even when nothing changed.

## Change Disc in RocketLauncher's Pause menu

RocketLauncher makes a disc list for a game whose name has `(Disc`, `(Disk`, `(Side`,
`(Tape`, `(Cassette`, `(Cart` or `(Part` in it. It looks in every `Rom_Path` folder for files
with the same name up to that word and an extension from the emulator's `Rom_Extension`. The
Pause menu then offers Change Disc (Change Disk, Change Side, …) with that list. Picking a
disc unpacks it if it is archived, then runs the module's `MultiGame:` step, which makes the
emulator swap.

- **The Pause menu must be on for the wheel:** `Pause_Enabled` under `[Pause]` in
  `Settings\<System>\RocketLauncher.ini`, and `ChangeDisc_Menu_Enabled` under
  `[General Options]` in `Settings\<System>\Pause.ini`, not `false` (`use_global` takes the
  value from `Settings\Global Pause.ini`). RocketLauncher's separate MultiGame menu
  (`MultiGame_Enabled`) isn't needed.
- **A disc's label is everything after `(Disc`:** `(Disc 2) (32X)` is listed as "Disc 2 32X",
  which a module's step may not match. Name later discs `<game> (Disc N)` with nothing after.
- **One kind of part per game:** the list holds only files named with the entry's own word
  (`(Side …` for an entry named `(Side A)`), so a game whose parts mix them (Side A, Side B,
  Disk 3) can't be joined.
- **Find the step:** search the module's `.ahk` for a line `MultiGame:`. Among RocketLauncher's
  modules, AppleWin, ActiveGS, WinVICE, Dolphin, PCSX2 (1.x), RetroArch and SSF have one, for
  example. Whether it works for a system is another matter: see RetroArch and SSF below.

On a real cabinet, the Commodore 64 (WinVICE), Apple II (AppleWin) and Apple IIGS (ActiveGS)
wheels list each game once and reach later disks and sides this way; the AppleWin module's
step needed fixing first.

### Modules without a disc step

A wheel whose module has no `MultiGame:` step still gets the menu item. Picking a disc then
closes the menu and changes nothing, with no error. On a real cabinet the Hatari, SimCoupe
and DuckStation modules had none. Turn the item off for those wheels in
`Settings\<System>\Pause.ini`:

```ini
[General Options]
ChangeDisc_Menu_Enabled=false
```

RocketLauncher keeps the line when it saves the file again. Turn it back on only together with
a working step. The Hatari module puts Disk 1 in drive A and Disk 2 in drive B at every start
(unless the game is set to `UseSingleDrive`), and further disks go through Hatari's own menu
(F12).

## PlayStation on DuckStation

DuckStation reads `.m3u` playlists and changes discs itself, so a PlayStation game can be one
entry without RocketLauncher's Change Disc. Its module has no disc step: turn the menu item
off as above.

- **The playlist** is `<Disc 1 entry name>.m3u` beside the discs, one disc per line, file names
  only:

  ```text
  <game> (Disc 1).chd
  <game> (Disc 2).chd
  ```

  List `m3u` first in the emulator's `Rom_Extension` (`m3u|chd|cue`), so RocketLauncher starts
  the playlist rather than the Disc 1 image.
- **Settings** (`settings.ini` in DuckStation's portable folder):

  ```ini
  [CDROM]
  AutoDiscChange = true

  [MemoryCards]
  Card1Type = PerGameFileTitle
  ```

- **Automatic disc change** (`AutoDiscChange`) moves to the next disc whenever the game stops
  the drive, which is what a game's "insert the next disc" screen does. A game that stops the
  drive while it boots jumps to disc 2 (or 3) at once, so start each new playlist for about
  20 s and check it is still on disc 1. For such a game, turn it off in its own settings file,
  `gamesettings\<serial>.ini`, one for each disc's serial (`SLUS-…`, `SLES-…`):

  ```ini
  [CDROM]
  AutoDiscChange = false
  ```

  Then change discs with DuckStation's next and previous disc hotkeys at the game's prompt:
  [binding them on a panel](controller-input.md#emulator-hotkeys-and-the-encoders-shift-button).
- **One memory card per playlist:** with `PerGameFileTitle` all of a playlist's discs share one
  card. The "per game title" card (`PerGameTitle`) joins discs only for games in DuckStation's
  own game database.

## Sega CD on RetroArch

Genesis Plus GX reads `.m3u` playlists and changes discs. It reads each line relative to the
playlist's folder: with full paths in the playlist the games didn't start, and with file names
only they did. A playlist can't name a disc inside an archive, so keep the discs as `.chd`
([chdman](#making-chd-discs-with-chdman)) or unpacked.

RocketLauncher's RetroArch module starts a game from its Disc 1 file. For PlayStation games it
writes `<game>.m3u` (the name without the disc words) from RocketLauncher's disc list at every
start and gives RetroArch that instead. Its Change Disc then opens the tray, presses
RetroArch's next or previous disc key and closes the tray. For other systems the stock module
writes no playlist, so its Change Disc only opens and closes the tray. For Sega CD the module
needed these changes:

- its Sega CD file check accepts `.chd` and `.m3u`;
- the playlist step runs for Sega CD too, and writes file names only;
- it finds the running disc in the list by its whole file name: RocketLauncher's disc list
  cuts each name at its first dot, so a title with "Vol. II" in it didn't match;
- discs still in an archive get no playlist and start as before;
- **Change Disc holds the eject key.** A running Sega CD game shuts an open tray again within a
  moment, and with the stock module's gap of about 220 ms between keys RetroArch stayed on
  Disc 1 with the tray open. What worked: wait 1 s after the Pause menu closes, hold the eject
  key down, press next or previous disc (keys 40 ms apart), let the eject key go, then press it
  again to close the tray.

Before each start the module writes its `Eject_Toggle_Key`, `Next_Disk_Key` and
`Previous_Disk_Key` (from `Modules\RetroArch\RetroArch.ini`) into the system's RetroArch config
as `input_disk_eject_toggle`, `input_disk_next` and `input_disk_prev`. To see which disc is
in, open RetroArch's Quick Menu, Disc Control: it shows the disc number only while the tray is
open.

**Every start on Disc 1:** set `initial_disk_change_enable = "false"` in the wheel's RetroArch
config (`config\<system>.cfg`). With it on, RetroArch's default, RetroArch remembers the last
disc of a playlist (`<game>.ldci` in the save folder) and a core that supports it starts there.
Genesis Plus GX ignores it; PicoDrive doesn't.

### Sega CD games that need the 32X

- **Use PicoDrive for them.** Genesis Plus GX has no 32X, so those games stop at "This Game
  requires the Sega 32X Attachment". The RetroArch module can start just those games on
  PicoDrive with a section named after the wheel entry (for a one-entry game, its Disc 1
  name) in `Modules\RetroArch\RetroArch.ini`:

  ```ini
  [<game name>]
  LibRetro_Core=picodrive_libretro
  ```

- **Change discs at the game's prompt.** PicoDrive's tray moves only when the game asks for a
  disc. A change at the Sega CD's start menu leaves "CLOSE THE CD DOOR" on screen.
- **Name the 32X disc `(Disc 2)`.** RocketLauncher lists `(Disc 2) (32X)` as "Disc 2 32X", and
  the module's playlist step leaves that disc out.
- PicoDrive keeps one save per playlist (`<game>.srm`), not Genesis Plus GX's shared backup
  memory.

## Sega Saturn on SSF

SSF reads its disc from DAEMON Tools' virtual drive. The SSF module's disc step opens SSF's
tray (Hardware, CD Open), mounts the chosen disc and closes the tray, and the module's own
notes say SSF can't swap discs in full screen. But when the Pause menu closes, RocketLauncher
runs the module's restore step (`RestoreEmu`, which puts SSF back to full screen) before the
disc step. On a real cabinet SSF then closed itself while it loaded Disc 2.

- **Keep Saturn games one entry per disc,** unless the module is changed to swap discs while
  SSF is still in a window.
- **The Pause key alone only freezes SSF:** the module sets `disableActivateBlackScreen`, and
  then `Disable_Pause_Menu` (`true` unless set) leaves the menu out. `Disable_Pause_Menu=false`
  in that wheel's `Pause.ini` brings it back.
- SSF keeps each game's own settings: [SSF per-game settings](cabinet-architecture-reference.md#ssf-per-game-settings).
  If DAEMON Tools refuses every mount after SSF was closed by force:
  [a stuck virtual drive](troubleshooting.md#library-and-launch-routing).

## Making `.chd` discs with chdman

A `.chd` keeps a CD in one compressed file that DuckStation, Flycast, PCSX2 and most RetroArch
disc cores read as it is, and a playlist can name it. Why that matters at every start:
[a disc game waits on the loading screen](troubleshooting.md#library-and-launch-routing).

```text
chdman createcd -i "<game> (Disc 1).cue" -o "<game> (Disc 1).chd" -c cdzl,cdfl
chdman verify -i "<game> (Disc 1).chd"
chdman extractcd -i "<game> (Disc 1).chd" -o "<check>\<game>.cue" -ob "<check>\<game>.bin"
```

- **`-c cdzl,cdfl`** compresses with zlib and FLAC only. chdman's default also tries LZMA
  (`cdlz`); with chdman 0.194 that took about 3.3 times as long, for files about 1% smaller.
- **Always do the round trip:** extract the `.chd` again and compare every track with the
  original (size and CRC32, or byte for byte) before the original goes. chdman 0.156 gave some
  Sega CD games' audio tracks back different; chdman 0.194 gave every track back identical.
  Use a recent chdman (MAME comes with one).
- **A Dreamcast `.gdi`** converts the same way. Extract it back to a `.gdi`
  (`-o "<check>\<game>.gdi"`) and compare each track's start, type and sector size too.

## How SpinDoctor sees multi-disc games

```text
spindoctor check-discs --system "Sega CD"
spindoctor update-db --system "Sega CD" --game "<game> (Disc 1)"
```

- **`check-discs`** checks a wheel's ROM folder: every `(Disc N)` file needs its earlier discs,
  beside it or in folders of their own, and every `.m3u` line must name a file that is there:
  [check-discs](commands.md#check-discs).
- **`update-db`** adds every ROM file that has no entry, so a plain run puts the later discs
  back on the wheel. Add new games by name with `--game`:
  [files you keep off the wheel](troubleshooting.md#library-and-launch-routing).
- **`organize --restructure`** plans another layout for the systems that use playlists: each
  multi-disc game in a folder of its own with `<game>.m3u` (the name without the disc words),
  which RocketLauncher finds as `<game>\<game>.m3u` for an entry of that name. Such a name has
  no `(Disc`, so RocketLauncher's Change Disc has no list for it; it suits emulators that change
  discs from the playlist: [organize](commands.md#organize).
- **`generate-media record`** gives a later disk the first disk's video on wheels that list
  each part: [games on several disks](generate-media.md#games-on-several-disks).
