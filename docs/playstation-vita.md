# PlayStation Vita games in Vita3K

SpinDoctor doesn't install emulators or supply games. These notes are about running
PlayStation Vita games in Vita3K from RocketLauncher. Checked with Vita3K 0.2.1
(continuous build 4445) on Windows 10: check again after an upgrade, on a copy first.

RocketLauncher has no stock Vita3K module. Vita3K runs games that are installed in its
own Vita file system, by their title ID, so a short module is enough: see
[Starting games from RocketLauncher](#starting-games-from-rocketlauncher). The wheel's game
files are only checked by RocketLauncher, never unpacked.

## Settings

Vita3K is portable when a `portable` folder sits beside `Vita3K.exe`. Everything then
stays in that folder:

| Path | What it holds |
|---|---|
| `portable\config.yml` | The settings, keys and pad binds. |
| `portable\fs` | The Vita file system: firmware in `os0`, `vs0` and `sa0`, games in `ux0\app\<title ID>`, saves in `ux0\user\00\savedata`. |
| `portable\vita3k.log` | The log of the last start. |

**Firmware.** Vita3K needs two files from Sony's update servers: the firmware
(`PSVUPDAT.PUP`) and the font package (a smaller `PSP2UPDAT.PUP`, the system fonts).
Without the fonts, text is missing in some games. Install each from the command line:

```bat
Vita3K.exe --version
Vita3K.exe --firmware "<folder>\PSVUPDAT.PUP"
Vita3K.exe --firmware "<folder>\PSP2UPDAT.PUP"
```

`--firmware` installs and quits without opening a window. Start these from Vita3K's own
folder, and run `--version` once first: it writes `portable\config.yml`. On a very first
run with no `config.yml`, `--firmware` returns before Vita3K has set its file system path,
so it may not install into `portable\fs`.

What a cabinet usually wants in `config.yml` (edit it while Vita3K is closed):

| Setting | Why |
|---|---|
| `initial-setup: true`, `show-welcome: false` | No setup wizard or welcome window at the first start. |
| `check-for-updates-mode: 0` | No update check (1 asks at every start). |
| `discord-rich-presence: false` | No Discord status. |
| `show-compile-shaders: false` | No "N pipelines compiled" notice in a corner while shaders build. |
| `pref-path: ""` | In portable mode the file system is always `portable\fs`; an absolute path here is left from a start without `-w`. |
| `log-level: 2` | Info. The default `0` (trace) writes a very large log. |

## Games

Vita3K installs `.vpk` and `.zip` app folders (decrypted, or NoNpDrm dumps with a
license), `.pkg` files with their zRIF, and `.vci` cartridge images. A folder can be
installed from the command line too: `Vita3K.exe "<app folder>"` copies it into
`ux0\app\<title ID>`, decrypts a NoNpDrm dump with its `sce_sys\package\work.bin`, and then
starts it. The title ID is the folder name, for example `PCSA00011`.

### No-Intro cartridge images (.psv)

No-Intro's Vita set holds raw cartridge images named `.psv`. They start with the card's
own partition table ("Sony Computer Entertainment Inc."), not with the header of the
PSVGameSD dumper's `.psv`, which held the cartridge key. Inside, the game partition (exFAT)
has the game in `app\<title ID>` and the card's license in `license\app\<title ID>\*.rif`,
and that license can only be opened with the cartridge key. So Vita3K can't install these
images as they are, and they can't be turned into a `.vci` either: a `.vci` keeps the
cartridge's own key data.

What works for each game, from your own console:

- A `.vci` dump of the cartridge (GcToolKit on a Vita with HENkaku or Enso). Vita3K
  installs it directly.
- The game's NoNpDrm license. NoNpDrm writes one when the game runs on such a Vita; a
  NoNpDrm dump has it as `sce_sys\package\work.bin`. It is 512 bytes, with the bytes
  `EF CD AB 89 67 45 23 01` at offset 8 (NoNpDrm's account ID), and its content ID at
  offset 0x10 must match the one in the cartridge's license. Copy the image's `app\<title ID>`
  folder out of the exFAT partition, add the license as `sce_sys\package\work.bin`, and
  install that folder. The game files are the same ones the cartridge holds; Vita3K
  decrypts them on install.

A license from the PSN release fits only when its content ID is the same as the
cartridge's, so compare them first. A whole NoNpDrm dump installs by itself either way.

### Add-ons (DLC)

Add-ons go in `ux0\addcont\<title ID>\<add-on ID>`, and each needs its own license beside
the game's: `ux0\license\<title ID>\<content ID>.rif`, where the content ID ends with the
add-on ID. A NoNpDrm add-on zip holds `addcont\<title ID>\<add-on ID>` with
`sce_sys\package\work.bin`, and installs like a game:

```bat
Vita3K.exe --frontend sdl -w "<add-on zip>"
```

Vita3K decrypts it into `ux0\addcont\<title ID>\<add-on ID>` and writes its license. There
is no game to start, so close Vita3K once `vita3k.log` says
`(DLC) [<title ID>] installed successfully!`. A free add-on with no license (only a marker
file) needs none.

**An add-on Vita3K can't read stops some games.** Add-on folders copied in without their
license, as some game dumps carry them, stay encrypted. A game that opens one quits a few
seconds after it starts, and `vita3k.log` shows it opening `addcont0:/<add-on ID>/...` just
before. Install a licensed copy of the add-on, or move its folder out of
`ux0\addcont\<title ID>`: the game then runs without it. On a real cabinet a rhythm game
quit about 7 s in until its two unlicensed add-ons were moved out. An add-on inside a game's
zip that doesn't decrypt (a small unlock file with no license of its own) can also stop the
whole install: install the game from a zip without it.

### Official updates

Some games run only with their official update. On a real cabinet, Minecraft - PlayStation
Vita Edition was black under Vulkan and crashed under OpenGL at version 1.49, and runs under
Vulkan at Sony's 1.84.

- A NoNpDrm dump often carries the game's update in `patch\<title ID>`, and Vita3K merges it
  into the game when the dump installs. A zip holding only `patch\<title ID>` installs over
  an installed game the same way.
- Sony's update list for a title ID (the `<title ID>-ver.xml` that Vita update finders read)
  names the update `.pkg`, its version and a `sha1sum`. Windows doesn't trust Sony's old https
  certificate, so read the list over http. The `sha1sum` is of the `.pkg` without its last
  32 bytes.
- Vita3K installs an update `.pkg` only with the game's license as a zRIF, the text form of
  its `.rif` in `ux0\license\<title ID>\` (deflated with libzRIF's fixed dictionary, then
  base64; tools that turn a `.rif` into a zRIF do this). This installs and quits without
  starting the game:

  ```bat
  Vita3K.exe --frontend sdl -w --pkg "<update .pkg>" --zrif <zRIF>
  ```

- Vita3K unpacks the update into `ux0\patch\<title ID>`, merges it into
  `ux0\app\<title ID>` and removes the patch folder. It changes the game's files in place, so
  back up the game's folder first: putting it back is the only undo.
- Not every update decrypts in Vita3K. One that doesn't leaves the game at its old version.
  An update doesn't fix a Vita3K bug either: a game that already has its latest update and
  still crashes needs a Vita3K build that fixes it.

### Dumps Vita3K won't install

Vita3K checks a NoNpDrm dump against the game's whole file list (`sce_pfs\files.db`) before
it decrypts. When files are missing it deletes what it copied, and `vita3k.log` says
`NoNpDrm installation failed, deleting data!`.

Dumps made for rePatch, a plugin for hacked Vitas, fail this way. Some of the game's own
files (videos, voices, a large data archive, or the files a fan translation replaces) were
taken out of `app\<title ID>` and put, decrypted, in `patch\<title ID>`, where rePatch reads
them. Repacking doesn't help: Vita3K wants the game's own encrypted files, and these are no
longer encrypted. Use another dump of the game, a NoNpDrm dump of the whole game. A
`patch\<title ID>` folder alone is no sign of this: NoNpDrm dumps often carry the official
update there.

A failed install can still leave a partial `<title ID>` folder behind in `ux0\app`, with
some of the game's files. Nothing uses it, so delete it.

### Games on another drive

Vita3K looks for a game only in its `ux0\app\<title ID>`, but that folder can be a directory
junction to the game's folder on another drive:

```bat
mklink /J "<Vita3K>\portable\fs\ux0\app\<title ID>" "<folder on the other drive>\<title ID>"
```

Vita3K runs the game through the junction, and a module's check for
`ux0\app\<title ID>\eboot.bin` works through it too. `ux0\addcont\<title ID>` can be a
junction the same way. Licenses and saves stay in Vita3K's own `ux0\license` and `ux0\user`.
On a real cabinet, 238 of 239 installed Vita games run this way from a second drive.

To install straight onto the other drive, use a second portable copy of Vita3K, with the
firmware installed, whose whole `ux0\app` is a junction to the folder on that drive. Each
game lands there decrypted as `<title ID>`, with its license in that copy's
`ux0\license\<title ID>\`. Then make the game's junction in the cabinet's Vita3K and copy its
license over. An update installed later through either Vita3K is merged into the folder
behind the junction.

- Remove a junction with `rmdir "<junction>"` in a command prompt, without `/s`: that takes
  away only the link. Some recursive deletes follow it and empty the game folder behind it
  (Windows PowerShell 5.1's `Remove-Item -Recurse`, for one).
- A copy or backup of `portable\fs` follows the junctions unless told not to (robocopy's
  `/XJ`), and then copies every game.

### Vita3K's compatibility list

Vita3K's `compatibility` repository on GitHub rates games, one issue per game, and Vita3K
keeps a copy of the ratings as `portable\cache\app_compat_db.xml`: one
`<app title_id="...">` per game, with its issue number and GitHub label numbers. Vita3K's
library window checks for a newer copy each time it opens. Games started with
`--frontend sdl` don't, so the copy is as old as the last time the library window was
opened.

| Label | Rating |
|---|---|
| `920344019` | Playable |
| `1260231985` | In-game + |
| `1344752299` | In-game - |
| `1344751053` | Menu |
| `1260231381` | Intro |
| `1344750319` | Bootable |
| `1260231569` | Nothing |

Other label numbers on a game are other labels, not ratings. The rating changes nothing in
how Vita3K runs a game: only the library window uses it. It is a good guide to which games
are worth adding: Playable and "In-game +" are; "In-game -", Menu, Intro, Bootable and
Nothing are not playable. A game with no entry may have one under its other region's title
ID. A game the list rates well can still fail on your build (on a real cabinet two of about
240 games picked this way crashed), so start each new game once.

## Starting games from RocketLauncher

```bat
Vita3K.exe --frontend sdl -w -r PCSA00011 -F
```

| Argument | What it does |
|---|---|
| `--frontend sdl` | A plain game window that runs the game given with `-r` and quits with it. Without it, Vita3K's library window opens too. |
| `-w` | Keeps `config.yml` as it is. Without it, every start writes the file back, with an absolute `pref-path`. |
| `-r <title ID>` | The installed game to start (its folder under `ux0\app`). |
| `-F` | Full screen. |

The game window's class is `SDL_app` and its title is `<game title> (<title ID>)`, so a
module can wait for `(<title ID>) ahk_class SDL_app ahk_exe Vita3K.exe`. Closing that window
ends the game, and Vita3K quits. Esc does nothing in the game window except close the
Vita's on-screen keyboard, so RocketLauncher's exit key needs the module to close the
window.

A module only has to map each wheel game to its title ID (an INI section per game is
enough) and check that `portable\fs\ux0\app\<title ID>\eboot.bin` is there. It must not
unpack the wheel's archive.

### PSN sign-in per game

`psn-signed-in` in `config.yml` (`0` or `1`) is what Vita3K tells a game about PSN. Vita3K
never goes online for it: it answers the game's PSN calls itself. Most games run with it
off, but some need it on, and a few stop when it is on. Tell them by what the game does:

| The game | Needs |
|---|---|
| Quits by itself after a few seconds, stays black, stays on "Please wait", or stops at a notice that you aren't signed in to PSN | `psn-signed-in: 1` |
| Sticks on "Lost connection to PSN" | `psn-signed-in: 0` |

A notice that offers to go on offline is not one of these: answer it and the game goes on.
A game that quits just after `vita3k.log` shows it opening `addcont0:/...` has an
[add-on it can't read](#add-ons-dlc) instead. When in doubt, start the game once with the
other value. On a real cabinet, 6 of 238 games needed it on (Broken Age, for one, quit after
15 s without it) and The Pinball Arcade needed it off; the rest run with it off.

Vita3K has no command-line switch for it (build 4445), and `-w` keeps `config.yml` as it is,
so a module sets it per game. Keep each game's value in the module's INI (a
`PSN_Signed_In=1` line in the game's section, with the default `0` under `[Settings]`), and
before starting Vita3K, rewrite the `psn-signed-in:` line in `portable\config.yml` when it
differs, leaving the rest of the file as it is. Vita3K reads it once, at start. Log the
change. A hand edit of that line is then undone at the next start, so set it in the INI.

## Panel and pads

**Keys** are in `config.yml`, one line per Vita control, with key names such as `KeyA`,
`ArrowUp`, `Enter` and `Unbound`; each control also has a `-alt` line for a second key.
The defaults use letters a keyboard encoder sends for other buttons, so check every line:

| Line | Default |
|---|---|
| `keyboard-button-cross` / `-circle` / `-square` / `-triangle` | `KeyX`, `KeyC`, `KeyZ`, `KeyV` |
| `keyboard-button-l1` / `-r1` | `KeyQ`, `KeyE` |
| `keyboard-button-l2` / `-r2` / `-l3` / `-r3` (PlayStation TV only) | `KeyU`, `KeyO`, `KeyF`, `KeyH` |
| `keyboard-button-start` / `-select` | `Enter`, `ShiftRight` |
| `keyboard-leftstick-*` / `keyboard-rightstick-*` | `W A S D` / `I J K L` |
| `keyboard-button-psbutton`, `keyboard-gui-toggle-touch` | `KeyP`, `KeyT` |

`keyboard-button-up` and the other D-pad lines start on the arrow keys. One way on a panel
with two sticks: player 1's stick as the left stick, player 2's as the right stick, the
face buttons and L/R on player 1's buttons, and the D-pad on four of player 2's buttons.
Set the lines a panel doesn't use to `Unbound`.

**PS4 pads** are SDL game controllers. The default `controller-binds` match the Vita's
buttons (Share is Select, Options is Start), the touchpad is the front touch screen, and
the pad's gyro and accelerometer are the Vita's motion sensors. The log says
"Controller has motion support" when it finds them. This works with DS4Windows'
DualShock 4 output ([PS4 pads with HidHide](ps4-pads.md)).

**Touch with a mouse or trackball:** in the game window, the left button touches the front
screen and the right button the rear touch pad, where the pointer is. RocketLauncher's
`Hide_Cursor=true` hides that pointer. `Hide_Cursor=custom` in the wheel's
`Settings\<System>\RocketLauncher.ini` shows a cursor from
`RocketLauncher\Media\Cursors\<System>\_Default\` instead; with no cursor file there,
RocketLauncher leaves the normal pointer showing.

## Testing

A launch on a hidden Windows desktop works, but pictures of a Vulkan game window taken
there with `PrintWindow` come out black. Judge such a test by the window title and the log: "Game started"
and, after a close, "Shutting down game". Keep a test quiet with `audio-volume: 0` in a
copy's `config.yml` rather than muting `Vita3K.exe` in Windows, which remembers a
program's mute.
