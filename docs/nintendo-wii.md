# Wii games held sideways in Dolphin

SpinDoctor doesn't install emulators or supply games. These notes are about Wii games
made for the Wii Remote held sideways, like a NES pad, played in Dolphin from an arcade
panel (a keyboard encoder) and a gamepad. Checked with Dolphin 2606 on Windows 10, with
DS4Windows' DualShock 4 copies read through SDL ([PS4 pads](ps4-pads.md)): check again
after an upgrade.

Only games played with the remote alone need a sideways layout. A game that takes the
Nunchuk plays in the normal one.

## Dolphin's input files

Dolphin's user folder is `User` beside `Dolphin.exe` when `portable.txt` is there, else
`Documents\Dolphin Emulator` if that exists, else `%APPDATA%\Dolphin Emulator`.
**File > Open User Folder** opens it. In it:

| File | What it holds |
|---|---|
| `Config\WiimoteNew.ini` | The Wii Remotes every game uses, `[Wiimote1]` to `[Wiimote4]` |
| `Config\Profiles\Wiimote\<name>.ini` | A saved layout: one `[Profile]` section, with the same lines as a `[WiimoteN]` section |
| `GameSettings\<game ID>.ini` | One game's own settings, the layout it loads among them |

Close Dolphin and back the files up before editing them. Each panel key goes after the
pad's bind as a term that names the keyboard, `DInput/0/Keyboard Mouse:<key>`, so the
pad's part stays as it was and either one works.

## Turn the D-pad, keys and pad

A game held sideways reads the remote's D-pad a quarter-turn round: the remote's Up is
the player's Left. Turn the binds to match, the panel's joystick and the pad's D-pad
alike:

| Wii Remote bind | Panel joystick | Pad D-pad (SDL) |
|---|---|---|
| `D-Pad/Up` | Left | `Pad W` |
| `D-Pad/Down` | Right | `Pad E` |
| `D-Pad/Left` | Down | `Pad S` |
| `D-Pad/Right` | Up | `Pad N` |

```ini
D-Pad/Up = `Pad W` | `DInput/0/Keyboard Mouse:LEFT`
D-Pad/Down = `Pad E` | `DInput/0/Keyboard Mouse:RIGHT`
D-Pad/Left = `Pad S` | `DInput/0/Keyboard Mouse:DOWN`
D-Pad/Right = `Pad N` | `DInput/0/Keyboard Mouse:UP`
Extension = None
```

- **Turn the pad's part too.** On a real cabinet, a layout with only the panel's keys
  turned left a PS4 pad's D-pad a quarter-turn out: Up moved the player left.
- **The main buttons are `Buttons/1` and `Buttons/2`** in these games. Put the panel's
  first two buttons there.
- **`Extension = None`** unplugs the Nunchuk for these games.
- **Don't also turn on Dolphin's `Sideways Wiimote` option** with these binds: it turns
  the D-pad a second time. It is for [games steered by tilting](#steered-by-tilting),
  with the D-pad left unturned.

## One layout per game

Dolphin loads a saved layout for one game when that game's settings name it, so every
other game keeps the normal layout.

1. Save the sideways layout as a profile, `Config\Profiles\Wiimote\<name>.ini`. Start
   from a copy of your `[Wiimote1]` lines under `[Profile]`: the profile replaces the
   remote's whole layout for the game, the pad's `Device` and binds included.
2. For each game, add this to `GameSettings\<game ID>.ini` (make the file if there isn't
   one):

   ```ini
   [Controls]
   WiimoteProfile1 = <name>
   ```

   The game ID is the six characters in the game's **Properties > Info**, and each region
   has its own. The number is the remote, 1 to 4.

- **Dolphin uses the profile only while that game runs**, and doesn't save it over
  `WiimoteNew.ini` when the game closes.
- **A game that needs a few more lines gets its own profile:** a copy of the sideways one
  with those lines changed, named in that game's own file. The sections below are such
  lines. When the sideways profile changes, change the copies too.
- **Leave RocketLauncher's own profiles off.** With the Dolphin module's
  `UseCustomWiimoteProfiles` on, it copies a stored whole file over `WiimoteNew.ini` at
  every launch, and edits made in Dolphin are lost at the next one.

## Games that switch to the pointer

Some games held sideways switch to a pointer mode whenever the remote points at the
screen, for a pointer helper or for first-person aiming (Super Paper Mario and Metroid:
Other M, for example). Dolphin's emulated remote always points at the screen unless its
pointer is hidden, so on a plain sideways layout such a game sits in pointer mode.

Hide the pointer until a button is pressed, in that game's profile:

```ini
IR/Hide = !toggle(`DInput/0/Keyboard Mouse:C` | `Shoulder L`)
```

- **`toggle()` turns on at one press and off at the next, and starts off;** `!` turns it
  round. So the pointer starts hidden at every game start, one press of the panel's `C` or
  the pad's L1 shows it, and the next hides it again.
- **Pick a button the game's sideways controls don't use.**
- **Once shown, the pointer follows the `IR/` binds.** A pad's stick aims it. A trackball
  or mouse can aim it too through the cursor, used only while the stick is untouched. The
  cursor reports where it is, not how far it moved, so with a plain `|` it would hold the
  pointer where it was left and the stick couldn't move it:

  ```ini
  IR/Up = `Right Y+` | if((`Right Y+` + `Right Y-` + `Right X+` + `Right X-`) * 4, 0, `DInput/0/Keyboard Mouse:Cursor Y-`)
  ```

  The `if` gives 0 while the stick is pushed any way. `IR/Down`, `IR/Left` and `IR/Right`
  are the same with `Cursor Y+`, `Cursor X-` and `Cursor X+`. The trackball's buttons go
  after `Buttons/A` and `Buttons/B` as `Click 0` and `Click 1`.

## Held upright for a moment

Some games held sideways ask for the remote to be stood upright for a move (Concentration
in Metroid: Other M, for example). Bind Dolphin's `Upright Wiimote` option to a button in
that game's profile. An option bound to a button is on only while the button is held:

```ini
Options/Upright Wiimote = `DInput/0/Keyboard Mouse:F` | `Trigger L`
```

## Steered by tilting

A game steered by tilting the sideways remote (Sonic and the Secret Rings, for example)
reads the remote's motion, and turned D-pad binds don't turn that. Use Dolphin's own
option in that game's profile instead. It turns the D-pad and the tilt and swing for the
sideways hold, so bind the D-pad unturned, and put the joystick on both the D-pad and the
tilt:

```ini
Options/Sideways Wiimote = True
D-Pad/Up = `Pad N` | `DInput/0/Keyboard Mouse:UP`
D-Pad/Down = `Pad S` | `DInput/0/Keyboard Mouse:DOWN`
D-Pad/Left = `Pad W` | `DInput/0/Keyboard Mouse:LEFT`
D-Pad/Right = `Pad E` | `DInput/0/Keyboard Mouse:RIGHT`
Tilt/Forward = `Left Y+` | `DInput/0/Keyboard Mouse:UP`
Tilt/Backward = `Left Y-` | `DInput/0/Keyboard Mouse:DOWN`
Tilt/Left = `Left X-` | `DInput/0/Keyboard Mouse:LEFT`
Tilt/Right = `Left X+` | `DInput/0/Keyboard Mouse:RIGHT`
```

Checked on a real cabinet with a keyboard-encoder panel and two PS4 pads: six sideways
games loaded their layouts through `WiimoteProfile1` and played from the panel, and the
pad's D-pad moved the right way once its part was turned. In the two pointer games one
button, on the panel or the pad, showed and hid the pointer; the upright hold worked, and
the tilt game steered from the joystick.
