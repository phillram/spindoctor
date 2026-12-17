# Pinball programs

SpinDoctor doesn't install pinball programs or supply tables or ROMs. These notes
are about starting Future Pinball, Visual Pinball X and Pinball Arcade from
RocketLauncher on a control panel wired as a keyboard. Checked with Future Pinball
1.9 with BAM 1.5-412, Visual Pinball X 10.8.0, and Pinball Arcade's DirectX 11
program (2016) with RocketLauncher's Pinball Arcade module 2.1.1: check again after
an upgrade, on a copy first.

## Keys

Future Pinball and Visual Pinball X read the keyboard through DirectInput, and
Pinball Arcade hooks it itself, so they can see a panel key before RocketLauncher's
AHK keymapper swaps it. Bind the panel's keys in the program itself, and keep the
keymapper for second buttons that do the same job. Pinball Arcade doesn't keep new
keys, so it needs [a remap started after it](#pinball-arcade).
See [controller input](controller-input.md).

## Future Pinball with BAM

BAM (Better Arcade Mode) is unpacked into Future Pinball's own folder and started
with `BAM\FPLoader.exe`. RocketLauncher's Future Pinball module supports this:
point the emulator's `Emu_Path` at `FPLoader.exe`, and don't rename it.

- **Its default keys are letters a panel may send.** In `BAM\bam.cfg`, `Cam = "C"`
  changes the camera, `Menu2 = "Q"` opens BAM's menu, and `SwitchToNextBall = "N"`
  and `SwitchToPrevBall = "P"` change the ball. Set the ones your panel sends to
  `9999`, the value BAM uses for an action with no key. Keep one menu key that isn't
  on the panel (`Menu = 192` is the key below Esc).
- **An update replaces `bam.cfg`,** so set those keys again afterwards.
- **Test a copy with care.** Once Future Pinball's type library is registered for
  your Windows user, each start of the program registers it again for the folder it
  runs from. After trying a copy, start the real one once, so table scripts don't
  depend on a folder you may delete.

### Future Pinball's own settings

Future Pinball keeps one set of settings for every table, in the registry under
`HKCU\Software\Future Pinball\GamePlayer`. Its Preferences menu sets them; close
Future Pinball before you change one in the registry.

| Setting | Registry value | On a cabinet |
|---|---|---|
| Model Render Quality | `ModelRenderQuality` | High: `2` (Medium is `1`, Low `0`) |
| Camera Follows the Ball | `CameraFollowsTheBall` | off: `0` |
| Resolution | `Width`, `Height` | the screen's, such as `1920` and `1080` |
| Widescreen | `AspectRatio` | `169` on a 16:9 screen |
| Keys | `LeftFlipperKey`, `RightFlipperKey`, `PlungerKey`, `StartGameKey`, `InsertCoinKey`, `NudgeLeftKey` and so on | the panel's keys, as the [scan codes](#visual-pinball-x) Visual Pinball X uses |

- **Keep Model Render Quality on High, or some tables crash as they start.** A table
  can give a part (a post, a peg, a target) a second, low-detail model for when it is
  far from the camera. On Medium, Future Pinball draws that model beyond a set
  distance, and on Low whenever the part has one; on High it always draws the full
  model. Some tables carry a broken low-detail model, and Future Pinball crashes on
  it. Medium is what it uses when the value isn't set. On a real cabinet that starts
  Future Pinball through BAM, 9 of 327 tables had such a model, and the three that
  crashed on Medium start on High. In PowerShell:

  ```powershell
  reg add "HKCU\Software\Future Pinball\GamePlayer" /v ModelRenderQuality /t REG_DWORD /d 2 /f
  ```

- **Camera Follows the Ball is on when the value isn't set:** the view zooms in and
  chases the ball. Turn it off for a fixed view of the whole table. F1 to F8 change
  the camera while a table runs, and F3 and F4 scroll with the ball whatever this
  setting says.
- **The resolution is 1024×768 when it isn't set,** stretched on a widescreen
  monitor. On a real cabinet, Video / Rendering Options didn't keep a new
  resolution, so set `Width` and `Height` in the registry.

## Visual Pinball X

RocketLauncher's stock Visual Pinball module is written for Visual Pinball 8 and 9:
it sends `/exit` and waits for version 9's dialogs. Visual Pinball X has no `/exit`.
Use a module that starts it like this:

```autohotkey
Run(executable . " -Minimized -Ini """ . emuPath . "\VPinballX.ini"" -Play """ . romPath . "\" . romName . romExtension . """", emuPath)
WinWait("ahk_class VPPlayer")
```

- **`-Minimized`** keeps the table editor out of sight; closing the table then closes
  the program.
- **`-Ini` is needed for a settings file beside the program.** Without it, 10.8.0
  uses `VPinballX.ini` in the user's AppData and ignores the one next to the EXE.
- **Keys are DirectInput scan codes** in `[Player]` (`LFlipKey`, `RFlipKey`,
  `PlungerKey`, `StartGameKey`, `AddCreditKey` and so on): A is 30, B 48, C 46,
  D 32, R 19, S 31, and the Left, Right and Up arrows 203, 205 and 200.
- **Move the defaults your panel sends:** Q quits, T is the mechanical tilt, D opens
  the debugger, O is a ball-debug key and P pauses. Give them keys the panel doesn't
  have, such as F5 to F9 (63 to 67).
- **Use 64-bit VPinMAME with the 64-bit program.** Tables that recreate a real machine
  need that machine's ROM; many original and electromechanical tables don't.

### RocketLauncher says it can't find the system's database

Started as its own system, RocketLauncher stops with “Cannot find”
`\Databases\Visual Pinball X\Visual Pinball X.xml` when that file doesn't exist. It doesn't
have to list any games, and the system doesn't have to be on the Main Menu. Create
one only when it is missing; never replace an existing list.

```xml
<?xml version="1.0"?>
<menu>
  <header>
    <listname>Visual Pinball X</listname>
  </header>
</menu>
```

The same applies to any system you start that has no HyperSpin game list yet.

## Pinball Arcade

RocketLauncher's Pinball Arcade module starts the DirectX 9 or the DirectX 11
program, picked with `Pinball_Version` in `Modules\Pinball Arcade\Pinball Arcade.ini`,
and waits for a program named `PinballArcade.exe`: give the one you use that name,
as the module's notes say. It steps through the game's menus to the table, so a
launch test needs [more seconds](combined-wheels.md#check-it).

- **The module stops DirectX 11 launches with “Cannot find” `…\settings.dat`.** It
  reads the game's save folder from `SavePath` under
  `HKCU\Software\PinballArcade\PinballArcade`, checks for `settings.dat` there and
  writes its own `Fullscreen` setting into that file. The DirectX 11 program keeps
  its display settings in `dx11_settings.dat` instead: on a real cabinet its first
  run wrote no `settings.dat`, so every launch stopped there. Put the module's "get
  user's save path" and "Update fullscreen setting" lines inside
  `If (pinballVersion != "DX11") { … }`. With DirectX 11 the module's `Fullscreen`
  setting then does nothing: the game's own settings decide
  ([below](#full-screen-changes-the-screens-resolution)).
- **Its default keys include letters a panel may send:** A, D, W and S nudge the
  table, C changes the camera and V locks it. Its Controls menu takes new keys, but
  on a real cabinet they were back to the defaults at the next start. Keep the
  defaults, and have the module start a remap after the game that turns the panel's
  keys into the game's and blocks the rest:
  [games that read the keyboard first](controller-input.md#games-that-read-the-keyboard-first).
- **It saves its settings only when a game ends.** It writes `Settings.ini` and
  `HighScores` in its save folder at Game Over, and its in-play camera view (1 to 4,
  shown at the bottom left) is kept there. RocketLauncher's exit closes it part-way
  through a game, so a change made in that session is lost; on a real cabinet,
  later launches closed that way left both files unchanged. To keep a change, make
  it and play that game to the end before you exit.

### Full screen changes the screen's resolution

On a real cabinet, the DirectX 11 program's full-screen mode switched a 1920×1080
desktop to 1600×1200, with black bars, though its settings asked for 1920×1080. Run
it in a window instead: set Window Mode to windowed in `PBAConfig.exe`, the setup
program beside the game. It keeps the choice as `Fullscreen` in `dx11_settings.dat`,
a file of hex text, which the game rewrites as it runs, so change it with the game
closed. Then have the module take the window's title bar and border off and fit it
to the screen, after it waits for the window (`WinWaitActive`):

```autohotkey
If (pinballVersion = "DX11") {
    WinGet, paHwnd, ID, %pinballTitleClass%
    paStyle := DllCall("GetWindowLong", "Ptr", paHwnd, "Int", -16, "Int")
    DllCall("SetWindowLong", "Ptr", paHwnd, "Int", -16, "Int", paStyle & ~0xC40000)
    DllCall("SetWindowPos", "Ptr", paHwnd, "Ptr", 0, "Int", 0, "Int", 0, "Int", A_ScreenWidth, "Int", A_ScreenHeight, "UInt", 0x60)
}
```

The desktop then keeps its own resolution, and the game fills the screen.
