# Synthetic-wheel media

Favorites, Recently Played and Most Played mirror source games' art. Recompiled
also has bundled system assets but is not a fourth statistics/favorites builder.

## Two media locations

| Location | Shows |
|---|---|
| `Media/Main Menu/` | System selector logos, backgrounds, themes, video/music |
| `Media/<System>/` | Game-list art, themes, videos and navigation sound |

Rebuilds and supported main-menu registration install missing bundled system
assets: `<System>.png` in Main Menu `Images/Wheel` and `Images/Backgrounds`,
`<System>.mp4` in `Video`, `<System>.zip` in `Themes`, `<System>.mp3` in `Sound`,
and `Wheel Click.mp3` inside the system's `Sound`. Missing HyperSpin
`Settings/<System>.ini` is also created where supported.
Rebuilds preserve existing assets. `mainmenu add <System> --apply` replaces all of
the wheel's bundled ones, which is also how to get new art after an update.

Main Menu backgrounds are 1920×1080 PNGs. HyperSpin shows them at their own pixel
size, so a larger picture shows only its top-left part: scale your own to the
screen first.

The click also needs `wheel_click=true` under `[sounds]` in that INI. Versions up
to 3.12.0 left it out. A rebuild (for Recompiled,
`mainmenu add Recompiled --apply`) now adds it when it is missing. To keep a wheel
silent, set `wheel_click=false`; that is left alone.

## Mirrored game media

Wheel builders mirror from the original system; fetch missing artwork there,
then rebuild. Default `auto` tries hardlinks, falling back to copies.
Linked files share bytes: keep an independent backup before in-place edits.
Custom target systems need ownership evidence; a real PCLauncher wheel is not
safe to overwrite merely because its launcher type matches.

## Themes and video

Bundled main-menu themes hide the video visual while its audio plays over the
background. Custom themes can change this. For broad legacy compatibility,
replacement videos should use MP4/H.264 Main profile, level 4.0, yuv420p and AAC.
Avoid B-frames for very-low-frame-rate static-image videos to prevent delayed
first frames. This is a conservative encoding recipe, not every decoder's limit.

If video is absent, check:

- Filename stem exactly matches the database system/game name.
- Theme zip and video exist in the correct Main Menu versus game-list location.
- HyperSpin's volume/playback settings permit it.
- `[video defaults] path=` is blank or points to the intended folder: a redirect
  replaces the local Video lookup; there is no per-game fallback.

## Blank fallback themes

```text
spindoctor theme-fill --system MAME
spindoctor theme-fill --system MAME --default
```

The first previews missing per-game theme zips. `--default` installs one
`Themes/default.zip` fallback instead. Repeat with `--apply`; existing themes
are never overwritten. Use the default option when one shared fallback suffices.

HyperSpin stretches a theme's 1024×768 canvas to the screen, and with
`forceaspect="both"` the video fills its `<video>` box. So each blank theme's
box is sized to its video's shape on the screen: the largest box of that shape,
centered. On a 1920×1080 screen a 4:3 video gets a 768×768 box (1440×1080 pixels,
dark sides), a vertical arcade game's 3:4 one 432×768, and a 16:9 video the whole
canvas. The screen is `[Resolution]` in HyperSpin's `Settings\Settings.ini`, or
`--screen 1920x1080`. A frame at a TV's or monitor's own pixel grid (an arcade
board's 320×224, a Commodore 64's 320×200, a Super Nintendo's 512×448, a DVD's
720×480) counts as 4:3, as it was drawn for a 4:3 screen, except on handheld and
other own-screen wheels (Game Boy, DS, N-Gage, Vectrex …), whose videos keep
their own shape. The `default.zip` box takes the shape most of the wheel's videos
and stills share (25 read); games of another shape can get their own theme with
`theme-fill` without `--default`. When the screen isn't known, or a video's size
can't be read (AVI, MKV), the box fills the canvas as before.

The video starts after half a second and takes a second to come in, behind the
game list. HyperSpin fades the list out as the video comes in, so a video that
starts at once takes the list away at once.

Main Menu entries work the same way (`theme-fill --system "Main Menu"`), each by
its own wheel's video, so a 640×480 Main Menu video from `generate-media
menu-video` plays 4:3 with dark sides and needs no 16:9 remake for this theme.

Blank themes from older builds fill the whole canvas, so on a 16:9 screen they
play 4:3 videos a third too wide. `--refit` sizes their box again (and that of
any blank theme whose video changed shape since), and touches no other theme.
Blank themes from 4.0.0 and earlier also played the video at once and in front of
the game list; `--refit` gives them the current timing and layer too:

```text
spindoctor theme-fill --all --refit
spindoctor theme-fill --all --refit --apply
spindoctor theme-fill --all --default --refit --apply
```

See [wheel setup](standalone-tools.md), [cabinet formats](cabinet-architecture-reference.md)
and [troubleshooting](troubleshooting.md#media-and-wheels).
