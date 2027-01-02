# LED animations

SpinDoctor makes LEDBlinky animation files (`.lwax`) for your control panel's
buttons: calm "cute" animations in 100 colorways, color fades, a button-mapping
test, and a library of about 280 ready-made effects. It also rates any `.lwax`
file for flashing.

Everything is on the **LEDBlinky** page, under **Animations > Make or check an
animation**, and in the `spindoctor ledblinky lwax` commands. Nothing is written
unless **Apply changes** is on (`--apply` on the command line).

## Make an animation

| What you want | GUI | Command |
|---|---|---|
| A calm animation, no flashing | Pick a **Cute theme**, then **Make cute animation** | `ledblinky lwax cute --theme cute_koi_moonlight --apply` |
| Your own colors on a cute animation | Change the **Colors** boxes (and **Seed**, where shown) before making it | `ledblinky lwax cute --theme cute_koi_pond --color2 FF9FFF --color2 D435FF ... --apply` |
| Every button fading through some colors | **Fade colors**, then **Make fade** | `ledblinky lwax fade --color FF0000 --color 0000FF --apply` |
| Find out which physical button is which | **Button test**, then **Make test animation** | `ledblinky lwax calibrate --apply` |
| Lots of effects to choose from | **Make the library** | `ledblinky lwax batch --apply` |

Each cute theme belongs to one of 20 patterns (koi pond, fireflies, gumballs,
aurora, ...). The patterns use their colors in different ways: the GUI says what
each **Colors** box is for and how many colors it takes, and
`ledblinky lwax cute --list` prints the same thing. Colors are hex `RRGGBB`.
Some patterns place things at random; a different **Seed** moves them around.

New animations go to the output folder's `LEDBlinky\lwax` folder, named after
the theme (`<theme>_custom` once you change a color, or the file name you
type). Making one again under the same name replaces it, unless you've signed or
changed it since: then yours stays, and the new one is saved as `<name>_2`.

The pattern library goes to `Downloads\spindoctor-lwax-patterns`. Making
it again updates the files it made there before, and leaves alone any you've
signed or changed and any it didn't make; the preview lists those.

The animations are laid out for the panel described in your
`LEDBlinkyInputMap.xml`. SpinDoctor reads it from your LEDBlinky folder (or a
copy in Downloads, or else its built-in example map). The cute animations and
the moving effects also assume the example panel's button positions; see the
[physical button layout](cabinet-architecture-reference.md#physical-button-layout).
On a panel laid out differently, try them before relying on them.

## Check for flashing

Every animation SpinDoctor makes prints its **flash check** rating. To rate
other files, signed or not, use **Flash check** (a folder or one file), or
`ledblinky lwax flash-check <folder or file>`. Ratings, worst first:

| Rating | Means |
|---|---|
| Strobe | The whole panel flashes 2.5 or more times a second |
| Fast blink | Half the panel or more cuts on and off together 4 or more times a second |
| Borderline | Buttons cut together 1.5 or more times a second, or the panel flashes twice in a second |
| Fast motion | Buttons cut on and off quickly, but the panel never flashes as a whole |
| Smooth | Everything else |

All 100 cute themes are Smooth. In the pattern library, the strobe, heartbeat,
checker, marquee and flashing fill/drain effects flash on purpose; the
`_soft` fill and drain files are their calm versions. The rating is a guide,
not a photosensitivity certification.

## Install

1. Copy the file into LEDBlinky's `lwa` folder.
2. Pick it under **Animations** on the LEDBlinky page and choose **Save**, or use
   `ledblinky patch-settings --fe-lwa "<file name>" --apply`. Only the settings
   you change are written, and the file has to be in the `lwa` folder.

### Signing (optional)

SpinDoctor's files aren't signed, and LEDBlinky plays them as they are. Only its
LedBlinky Config program checks for a signature. To add one:

1. Open the file in `LEDBlinkyAnimationEditor.exe` (in LEDBlinky's
   `Plugins\LEDBlinky` folder).
2. Choose **Animation > Save As** without editing anything. Saving signs the
   file and matches it to the editor's own input map.

Editing a signed file by hand breaks its signature.

## If something looks wrong

- **The frontend's navigation buttons stay lit in one color during an
  animation:** LEDBlinky's `Settings.ini` has `LightFEControls=1`, which lights
  the frontend's controls on their own. Set it to `0` to let the animation use
  every button. Which you prefer is up to you.
- **LedBlinky Config says the signature is missing or invalid:** the file wasn't
  saved through the Animation Editor. It still plays; to stop the message, sign
  it (see above).
- **An effect lights the wrong buttons:** check your `LEDBlinkyInputMap.xml`
  with the button test.
