# Generate missing media

`generate-media` makes the wheel pictures, videos and screenshots a wheel is
missing, on the PC. The GUI's **Generate Media** page runs the same commands:
pick the games in step 1, one kind of media in step 2, and look at the batch and
put it in in step 3. Options you rarely need are under **More options**.

![The Generate Media page, with its three steps](screenshots/13-generate-media.png)

It needs no internet: no scraper account, artwork service or AI. Titles are
drawn with a font Windows already has, and videos are recorded from the games.
Recording and placeholder clips need ffmpeg and ffprobe, next to SpinDoctor's
EXE, on PATH, or in [`ffmpeg_path`](configuration.md). Drawing needs Pillow,
which the Windows EXEs include (`pip install "spindoctor[preview]"` otherwise).

Boxes, discs, cartridges, themes and backgrounds are not made: an invented one
would be wrong art. Import or fetch those. RocketLauncher's launch screens are
made, from each game's own pictures ([Launch screens](#launch-screens)).

## In short

```text
spindoctor generate-media list --all
spindoctor generate-media wheel-pictures --system "Sega Naomi" --apply
spindoctor generate-media record --system "Sega Naomi" --count 5 --apply
spindoctor generate-media launch-screens --system "Sega Naomi" --apply
spindoctor generate-media put-in
spindoctor generate-media put-in --apply
spindoctor generate-media undo --apply
spindoctor generate-media undo --system "Sega Naomi" --game "Virtua Tennis" --apply
```

Everything made waits in a staging folder of its own, with a `review.html` to
look at. `put-in` then copies it into HyperSpin's media, only where a place is
still empty or holds a placeholder; a drawn title or placeholder replaces only
an older one. Delete a file from the staging folder to leave it out. With
`--system` or `--game` only those files go in (again, if they were in before),
and the rest of the batch stays waiting (`stages` shows how many). So does a
file whose place is filled: it is listed with the reason, and goes in once the
place is free. To put it over what is there, name its batch:
`put-in BATCH --overwrite`. `put-in --all --overwrite` passes it over, as its
place may hold a real logo by then. Without a name, `put-in` takes the newest
batch that has something to put in. `undo` takes the last batch out again and
brings back what it replaced; so does `media-scan --undo`. A file changed or
replaced since it was put in is left alone and named
([what undo keeps](media-sources.md)).

A bad take found after it went in (an error screen, a black clip, a first-run
menu) comes out on its own: `undo --system WHEEL --game GAME` (GUI: type the
games in **Only these games**, then **Undo**) takes out only those
games' files, by name or title with `*` and `?`, from whichever put-in brought
them, not just the last. For each place it takes out the file there now and
brings back what that file replaced. The rest of the put-in stays in, and its
record forgets those files, so a later `undo` of it doesn't touch them again.
A place another import has filled since, and a file changed since, are left alone
and stay in the record. Without `--apply` it only lists the files. The take stays in its batch, and still counts as put
in: re-record the game, or `put-in BATCH --game GAME --apply` puts it back.
If a file was moved out by hand, either `undo` says it is already gone and
carries on.

After several runs (a re-run of the games that came out badly, a redraw), put
them all in at once with `put-in --all` (GUI: **Put in all waiting**). Each
place gets the best file of all the waiting batches: real media over a drawn
title or placeholder, a video over a still, then the newest. So it doesn't
matter which batch was made first, and one `undo` takes them all out again. A
file that loses its place to another batch's better one counts as done.

Names given with `--game` match the game's name or title, with `*`, `?`, and
`[...]` patterns; a name with square brackets, such as `Elite [BBC]`, also
matches as it is written. A name that matches nothing is named in the output.

To skip the look first, `--put-in` on `wheel-pictures`, `record`,
`placeholders`, `menu-video` or `launch-screens` puts the batch in as soon as it is made, the same way (GUI: check
**Put in as soon as it's made**). A long recording then ends with the
videos on the wheel. The batch stays in staging, and `undo` takes it out.

So each step is its own choice: without `--apply` a run only plans (what, and
for `record` how long) and changes nothing; `--apply` makes into staging;
`--apply --put-in` also puts it in. Only missing media is made and filled by
default. `--overwrite` on `wheel-pictures`, `record`, `menu-video`,
`launch-screens` or `put-in` also takes games that already have media and
replaces it: `wheel-pictures -g "Sega*" --overwrite` draws
those games' titles again whatever they have. The old files are kept, and
`undo` puts them back. Placeholders never replace media, even with it.

In the GUI these are two boxes. **Also games that have one**, in step 2, is for
making: it also makes media for games that have it. It is off again when you pick
another kind. **Replace what the games already have**, in step 3, is for putting
in: with **Apply changes** on, **Put in** and **Put in all waiting** first say how
many files they replace, and with files from which batches, and ask. HyperSpin's
own No Video clip is replaced also with it off, so SpinDoctor asks about that one
either way. With **Also games that have one** and **Put in as soon as it's made**
both checked, making asks first, because the new files then replace the old ones
at once.

**Put in only the games named in step 1** puts in part of a batch, and the rest
goes on waiting. With **Apply changes** off, the buttons of step 3 read **Show
what goes in** and **Show all waiting** and only preview.

![Check and put in: the list of batches, the buttons to look at one, put it in, undo it, and delete it, and two checkboxes](screenshots/13-generate-media-put-in.png)

A video for a game that has a still in the video's place (`<game>.png` in its
`Video` folder) goes in as `<game>.mp4`. With `--overwrite` it replaces the
still: the still is kept, and `undo` (or `undo -s WHEEL -g GAME`) puts it back.
Without `--overwrite` the still stays beside the video, and the dry run and the
summary say which games keep one. HyperSpin plays the video and never shows a
still beside it.

Staging is `<output_dir>\generated-media`, or `~/.spindoctor/generated-media`
without an `output_dir`; `--stage-dir` names another. Batches stay there after
`put-in`. Delete one you no longer want with **Delete batch…**, or:

```text
spindoctor generate-media stages
spindoctor generate-media delete "2026-11-22_100000 recordings"
spindoctor generate-media delete "2026-11-22_100000 recordings" --apply
```

That deletes the batch's folder, with every file in it. What was put in from it
stays in HyperSpin, and `undo` still takes that out. A batch that is being
recorded is left alone. `stages --json` gives each batch's systems and how many
files it holds, have been put in, and still wait.

## What counts as missing

`list` judges each wheel the way HyperSpin looks for its media.

| Column | Meaning |
|---|---|
| No pic | No `Images\Wheel\<game>.png` (or `.swf`) |
| Hidden | Not on the wheel because of that: `wheels_only=true` |
| Drawn | Only a title SpinDoctor drew |
| No video | No `.mp4`, `.flv` or still where HyperSpin plays the video |
| From disk | Of those, a later disk, side or tape whose first part has a video or still, which `record` copies to it ([Games on several disks](#games-on-several-disks)) |
| Still | A `.png` in the video folder, which HyperSpin shows instead of a video |
| Placeh. | Only a placeholder |
| Bad pic / Bad video | A file is there, but holds no picture or video |

Videos are looked for in `Media\<System>\Video`, or only in the folder that
`[video defaults] path=` names. A clone that plays its parent's video
(`use_parent_vids=true`) isn't missing one. Games HyperSpin doesn't list, and
games on the ignore list, are left out. `--details` names the games.

A file's name isn't enough: scrapers leave files that hold nothing HyperSpin
can show, an empty file, a few bytes, or text such as `NOMEDIA` where a site
had no video (one was `CORE (Europe).mp4`, 7 bytes). HyperSpin goes by the
name, finds the file and shows nothing. So `list` reads the first bytes of
each file, and one that holds no picture or video counts as missing: Bad pic
or Bad video, with the file and what it holds under `--details` (`--json` and
`--csv` carry it as `bad_files`). `wheel-pictures` draws those games, `record`
records them (the dry run names the file), `placeholders` gives them one, and
`put-in` replaces such a file and keeps it for `undo`. A video goes in beside
such a still, as HyperSpin plays the video first; another file of that kind
under another name has to be moved out first, and `put-in` says so. `doctor`
(Media file contents) lists every such file in `Media`, boxes and backgrounds
included. A file of another kind than its name (an MP4 video named `.flv`, a
JPEG picture named `.png`) shows all the same and counts as media.

What `list` counts is what HyperSpin shows now. When some of it is made and
waiting in staging, `list` says how much and how to put it in, `--details`
adds "waiting in staging" to those games, and `--json` / `--csv` carry a
`waiting` field.

`audit` counts media slots and knows no stills, redirects or parent videos, so
its numbers differ.

## Wheel pictures

A picture already on the PC is reused when it is clearly the game's: its
parent's, one in the same folder under nearly the same name that belongs to no
game, or the same game's on another wheel (same database name, year and maker).
`--no-copy` skips that. Otherwise the title is drawn as a transparent PNG, the
usual size of that wheel's other pictures (400x175 where there are too few to
tell), in `--style chrome`, `gold` or `white`, or like a lit display: `lcd`
(a handheld's greenish LCD), and `led`, `vfd` and `neon`, which glow in their
color instead of casting a shadow. `--font` takes a font file, or the name of
one installed on the PC (`--font bahnschrift`, `--font impact`); without it a
heavy font is picked. A title with letters the font lacks (a Japanese one in
Impact) is drawn in another font that has them. A wheel's Main Menu logo is drawn the same way:
`--system "Main Menu" --game "<wheel>" --style vfd`. `--colors
TOP,MIDDLE,BOTTOM` (`#rrggbb` each) replaces the style's letter colors.
`--effect` puts a `shadow`, a `glow` or nothing (`flat`) round the letters,
and `--glow-color #rrggbb` colors the glow. `generate-media fonts` lists every
font installed on the PC by the name `--font` takes (`--find bebas` narrows
it).

The titles drawn for one wheel share one letter size (`--letters even`, the
default), so they look alike: the size most of the wheel's titles in the batch
fit, while only the longest go smaller. On their own, "Goony" would fill its
picture and "House M.D. - Episode 1 - Globetrotting" would get letters a third
as tall. Each drawn picture keeps that size (in the PNG), so games added to the
wheel later get the size of the titles drawn before, and the run says so
("Doom: letters as tall as its 666 title(s) drawn before"); a new title too
long for it is drawn as large as it fits, like the longest of the first batch.
A batch that draws every drawn title of the wheel again (`--redraw`) works out
a new size, which its pictures then keep. Titles drawn by a SpinDoctor that
didn't keep the size don't say it: the run says so, and one `--redraw` of the
wheel draws them all at one size. Only titles put in count, not ones still
waiting in staging. `--letters each` draws every title as large as its picture
allows. Long titles break where their phrases do: at a subtitle's dash, or
after `!`, `?`, `:`, `;` or `,` ("Tales to Enjoy!" / "The Ugly Duckling"). A
title with a subtitle that takes several lines starts a line at each dash,
and the dash is left out ("Assassin's Creed III" / "Liberation"). Its main
title and subtitle are each split on their own only when, kept whole, their
letters would be less than 85 % as tall: "Atelier Ayesha Plus" / "The
Alchemist of Dusk", but "Another World" / "20th Anniversary" / "Edition".
"The", "of", "&" and the like are never left alone on a line below the
first ("E.T." / "The Extra-Terrestrial").

In the GUI, **Wheel pictures** and the logo under **Main Menu logo and video**
share a small designer: pick a style, any installed font (the list
loads the first time it opens), an effect with its glow color, and your own top,
middle and bottom colors (click a color button for the color dialog), and
see a preview of the wheel's name or any text before anything is made. The
design is remembered for the next time. The preview is
drawn as large as it fits, while a batch gives its titles one letter size. With
**All systems** checked, every wheel's Main Menu logo is drawn. The
preview's background (dark and light, dark, light, or a checkerboard) is only
for looking: the picture is see-through and shows the theme behind it.

![Wheel pictures: style, font, colors, effect and a preview of a sample title](screenshots/13-generate-media-wheel-pictures.png)

With `wheels_only=true`, a game without a picture isn't on its wheel, and
appears as soon as it gets one. Such games are left out unless you pass
`--show-hidden`, so extra disks and sides that are meant to stay hidden do.

Drawn titles count as missing, so `fetch-media` or an import replaces them with
a real logo. A run leaves them as they are and says how many it left;
`--redraw` draws them again in another design (GUI: "Draw again the titles
SpinDoctor drew before"), and `put-in` then replaces the older drawings. The
GUI always draws the Main Menu logo again when that is what you design, and
never copies a picture with a similar name for it. Two different games
of one wheel that would draw the same title (two makers' "Electronic Football")
get what tells their descriptions apart: "Electronic Football - Conic". A
game's regional copies and revisions keep one title.

The title drawn is the game's description without its "(USA)"-style tags. A
bracket is a tag only after a space or right after another tag, and only when
it holds no other bracket, so a bracket inside a word stays ("Deadliest
Dem(o(li)ti)on"). A disk, side, tape, part, volume, episode or chapter tag
stays as a subtitle, so a game's parts don't all look the same: "(Disk 2 of
3)" is drawn "Disk 2", "(Episode 1)" "Episode 1".

## Recording games

`record` launches each game through RocketLauncher, as
[launch tests](workflows.md#launch-tests) do, lets it run `--wait` seconds (20),
waits up to `--settle` more (40) for a picture that moves, records `--seconds`
(35), and closes it with its exit key. Play statistics are put back after every
game.

With `--screenshots`, `--settle` waits instead for a picture that isn't black
or nearly black. A still needn't move, and many title screens stand still, so a
game that shows a picture by the end of `--wait` isn't held up. A still that is
nearly black even when `--settle` runs out (less than 0.5% of it lit: a few
letters on black) isn't saved: "the picture was nearly black". A game's own
screen of a few words on black (about 1% lit), or a handheld's LCD or LEDs on
black, is more than that, so it is kept. `--settle 0` takes the still at once,
whatever it shows, except a black one. The plan's time counts none of
`--settle` for stills, since hardly any game is still dark after its wait. A
loader, notice or test screen that shows a picture can't be told from the game:
give such games a longer `--wait`.

Before it starts:

- It picks the games with no video, those with nothing at all first. A still
  in the video's place doesn't count as a video, so those games are picked
  too, last, and the plan says how many of them only have a still.
  `--skip-stills` (the GUI's **Skip games that have a screenshot**) leaves them out and
  records only games with nothing; `--screenshots` already does.
- It launches nothing without `--apply`, and asks first (`--yes` skips that).
  The plan says how many games and how long: the wait, half the settle time and
  the recording, plus about 18 seconds per game (launch, close, cleanup and the
  pause before the next) and 90 for the run.
- It refuses while HyperSpin or a game is open, and waits until nobody has
  used the keyboard or mouse for 15 seconds.
- It starts no new game after `--minutes` (30). `--resume` carries on later: it
  names the wheel and the start of the recording it continues, and leaves out
  games that have got a video since. Its videos go into the same batch, which
  waits again for them if it was put in already.
- It launches no later disk, side or tape of a game whose first part has a
  video or still: it copies that to it
  ([Games on several disks](#games-on-several-disks)).
- It never launches a wheel entry that isn't a game, which the plan lists as
  "not a game" with the reason: SpinDoctor's own `install-tools` helpers (Shut
  Down Cabinet, Restart Cabinet, Refresh All …), entries whose PCLauncher
  program is one of their `.bat` files, `shutdown.exe` or a program given
  `shutdown` or `restart`, and names that read as a power action ("Exit To
  Windows", "Restart PC"; on a PCLauncher wheel also a power word alone, such
  as "Shutdown"). Recording a Toolkit wheel would otherwise restart or switch
  off the PC. Nor is a PCLauncher entry launched whose program is never the
  game: an uninstaller (Inno Setup's `unins000.exe`, whose "remove
  completely?" box has Yes as its default button, so a key played to the game
  could uninstall it), an installer (`setup.exe`), a runtime installer
  (`vcredist_x64.exe`, `DXSETUP.exe`) or a crash handler
  (`UnityCrashHandler64.exe`). Its reason gives the `pc-fix-exe` command that
  points the entry at the game's own program. `spindoctor test` skips them
  the same way.

While it runs, leave the PC alone. Any key, control-panel button or mouse click
stops it and closes the game; so do **Stop** and Ctrl+C. **Stop after this
game** finishes and saves the recording in progress first. The click on it
interrupts the take, so the game is brought back to the front and its recording
starts over. Game pads are not watched.

It also stops after `--stop-after-failures` games (5) in a row that didn't
start: RocketLauncher closed or showed an error, or nothing opened, before any
picture. That is almost always the emulator or its module failing for every
game (a missing BIOS, a file the emulator downloads on a game's first start
while the PC is offline, a broken setting), and the run would otherwise go
through every game left with nothing to show. It says what RocketLauncher said
about the last one: start one of those games by hand to see what goes wrong,
fix that, and `--resume` carries on. Only games that never opened count; a
game that opened starts the count again, whatever came of it (a black picture,
a still only, a game that closed by itself). `--stop-after-failures 0` never
stops; the GUI's runs use the default.

A black or frozen picture, or another window in front of the game, never
becomes its video. A picture is black when 99.99% of it is dark, so a
handheld's small screen on black, or a pinball's few lit LEDs, is not. A picture
that changes nowhere for 2 seconds is standing still; a small change counts (a
ball, a few LEDs), and a take that stands still most of the time makes a still
instead, unless it's black. Both are judged on the part of the picture that is
kept (`--crop`, below), so a black game inside a lit bezel is black.

A nearly black video isn't saved either: "the picture was nearly black". That is
a take in which nothing but a spot ever lit up: less than 5% of the picture,
with nothing lit outside a box too small to be a game, such as a loading icon
turning in a corner of a black screen (neither black, since the icon is lit,
nor standing still, since it turns). The take is judged on everything it showed
at any moment, cut as the clip would be, so a game's dark scenes are kept: one
moment of a game can be a few words on black, but over a whole take a game
lights up a box the size of a game, however little of it (a handheld's LEDs, a
vector game's lines, words down the screen). `--settle`
doesn't wait past such a loader, since it moves: give those games a longer
`--wait`.

Most arcade and console games show their own demo, and that is what gets
recorded. Games that do nothing until someone plays (handheld electronic games,
many computer games) need keys:

- `--press 3:Enter` presses a key that many seconds after each game's window
  opens: Start, or `--press 2:5 --press 3:1` for a coin and Start.
- `--play "Up Down Left Right A B"` then presses one of those keys at random,
  about once a second, while it waits and records.
- Join keys with `+` to hold them together, in either option: `--press 6:Left+R`
  presses Start while Left is held, which Coleco's Head to Head games need to
  begin.
- A key can also be a click in the game's window, in either option and in a
  keys file: `Click@X%,Y%` clicks X percent across and Y percent down its
  inside (the primary screen if no game window is found), `RightClick@X%,Y%`
  with the right button (Vita3K's rear touch pad). Emulators of touch-screen
  handhelds (melonDS, RetroArch's melonDS DS core, Azahar, Vita3K) take it
  for a tap of the stylus, so a game waiting on "Touch to start", a profile
  or a language screen gets going. With a DS's touch screen below the top
  one, `--press 25:Click@50%,75%` taps its middle, and
  `--play "A B Click@50%,70%"` keeps tapping it while the game is played.
  After each click the mouse pointer goes back where it was, so it isn't left
  over the picture. The % signs may be left out (a `.bat` file needs that).
- `--keys-file handheld-keys.txt` gives games their own keys, so one run can
  record a whole wheel of games that each start differently. One game per line:
  its name or title (`*` and `?` work; quote a title with spaces), then
  `--press` and `--play` as on the command line. A listed game gets only its
  own keys, one with nothing after its name gets none, and the rest get the
  run's. `#` starts a comment:

  ```text
  # MAME's handhelds, with a control panel's keys (A-F buttons, R Start, S Select)
  h2hhockey        --press 6:Left+R --play "Left Right A Left+R Right+R"  # Start while Left is held
  "Computer Gin"   --press 2:D --play "A B C D"                           # Deal, then play
  wildfire         --play "C A B"                                         # shooter, flippers
  rzindy500        --press 6:R --press 8:R --play "Left Right Up A"
  ```

  MAME's own notes on a handheld (in its driver's source) often say how it
  starts. If a game still doesn't start, press later (6 s rather than 2 s) and
  put its start keys in `--play` too, where they are held longer. `--resume`
  keeps the file's keys; the GUI's field is "Games' own keys (file)".

A dialog box the game shows as it starts (an engine's version box that its
starter answers a moment later) gets `test_popup_grace` seconds (5) to go, as
in [launch tests](workflows.md#launch-tests). Keys wait while it is up, so they
reach the game, not the box, and recording starts once it has gone. A box that
comes up while it records spoils that take. The reason quotes what the box
says, as launch tests do.

Use the keys the games are set to (the control panel's, on a cabinet). The
recorder's own key presses and clicks don't stop the run; arrow, Home, End,
Page Up/Down, Insert and Delete reach the game as those keys, not the number
pad's. Keys that quit or pause the game don't belong in `--play`. Games like
Simon end at the first wrong key: give them Start in `--play` too, so a new game
starts often. `--settle 3` keeps such runs short, since the game starts moving
once played.

Sound is the PC's own output, through Windows' loopback, brought to about
-20 dB. Without a usable sound device the clip is silent; `--no-sound` asks for
that. The clip is H.264 Main with AAC, at most 640x480 (`--size`, below), at 30 frames a second.
`--crop auto` drops black bars, read from the brightest picture of the whole
take, so a score line or a row of LEDs on black stays in, and a tall game (a
handheld's portrait screen, at least 60% of the height) or a wide one keeps its
shape. It also drops a still border, read from the brightest and darkest
pictures: a band down both sides (and above and below too, when that is what
frames the game) that is lit but never changes, like the console bezel
RetroArch can draw beside a 4:3 game. It goes only when what is left is within
3% of 4:3 or 16:9 (and is then cut to exactly that shape) and looks like a
game: at least a quarter of it changed, or it stayed dark (a black game). The
narrower side's band comes off both sides, so a game's own
score panel that never changes on one side stays in, and a handheld's artwork
round its screen, mostly lit and still, keeps everything. A take `auto` cuts is
read a second time, for the black and frozen checks on the part kept. A game
whose own picture stands still at both edges can hide the bezel from `auto`:
for a wheel known to have one, `4:3` is surer. `4:3` keeps the middle, judged
in the same run; `full` keeps the whole screen, bezel and all.
`--screenshots` takes a still only. MAME writes `cfg\<game>.cfg` when a game closes: `--cleanup remove`
takes such files out again (see [launch tests](workflows.md#launch-tests)).

The black bars that scaling leaves are the same on both sides, and `auto`
drops only those. A dark band wider on one side than the other is part of the
game's own screen that stayed dark all through the take: a dark scene whose
only lit part was a score bar at the top, or a picture off to one side. That
way the whole screen is kept, not a strip of it. The narrower band goes, from
both sides, only when the picture fills the take the other way and what is
left is a whole screen (4:3, 3:4, 16:9, or two 4:3 screens side by side): then
it was the screen's bar, and a game whose own edge stays dark on one side
loses only that. Two-screen, stacked, vertical and handheld games sit in the
middle, so they keep their shape. A dark scene whose lit part happens to sit
in the middle can still be taken for the game's screen; record such a game
again with `--crop 4:3` or `full`.

`--size` sets the box each clip and still is fitted into: 640x480 by default,
the size of most HyperSpin videos. The clip keeps the game's shape inside it,
with no black bars, so at 640x480 a 16:9 game comes out 640x360 and a 4:3 one
640x480. A theme with a large 16:9 video box shows a 640x360 clip soft: use
`--size 1280x720` for it, and a 16:9 game comes out 1280x720, a 4:3 one
960x720. A game is recorded at most 1280 wide, so `--size` goes up to
1280x960, no larger. `--resume` keeps the size the run was started with. GUI:
**Size**, beside **Picture**, under **More options**. That **Picture** is
`--crop`: **Cut off black bars** is `auto`, **Middle 4:3 part** is `4:3`, and
**Everything** is `full`.

```text
spindoctor generate-media record -s "PC Games" --size 1280x720 --apply
```

Stills go into the video folder, where HyperSpin shows them in the video's
place. Artwork slots hold boxes, cartridges or discs depending on the theme, so
nothing is put there.

## Games on several disks

A computer game on several disks, sides or tapes is one wheel entry per part:
`Realms of Darkness (USA) (Disk 2) (Adventure 2)`, `Hollywood Squares (USA)
(Side B)`, `... (Disk 1 Side B)`, `... (Tape 2)`. Only the first part starts
the game. Launched alone, a later one shows "FILE NOT FOUND", "SYNTAX ERROR", a
data disk's garbage or a blank screen, so its recording would be no use.

So `record` gives a later part the video (or still) of its game's first part
instead, the way wheel pictures reuse the same game's picture. The parts of one
game are the entries on the wheel whose names match up to their first
`(Disk`, `(Side`, `(Tape` or `(Disc`, and the first part is the lowest disk,
then side (Disk 1 / Side A) that has a video or still. Each part after it that
has no video gets a copy of that file under its own name, in the batch, so
`put-in` puts it in and `undo` takes it out like anything made; one with a
still gets the first part's video, and is left out when that part has only a
still too. A part before it with no media (Disk 1, when only Disk 2 has a
video) is recorded as usual, and so is every part of a game none of whose
parts has media: record the first disk on its own (`--game`) first, and the
next run copies its video to the others.

The plan names each copy ("uses ... (Disk 1)'s video") and its size. Copies
don't count toward `--count`, and a run of copies alone launches nothing, so it
needs no ffmpeg, no quiet PC and no Windows. `--overwrite` copies the first
part's media over a later part's own. `--no-copy` launches every part as before
(GUI: uncheck **Later disks and sides get the first one's video**). `list`
counts these games as From disk, `--details` names the part copied, and
`--json` / `--csv` carry it as `from_part`.

## A wheel's Main Menu video

While a wheel is picked on the Main Menu, HyperSpin plays
`Media\Main Menu\Video\<wheel>.mp4`. `menu-video` makes one from the wheel's
own game videos: 7.5 seconds of each of 8 of them, spread over the wheel, with
short fades, at 640x480 with their sound. `--game` picks the clips (in the
order given), `--count` and `--seconds` change how many and how long, and
`--from` where in each clip its part starts (8 seconds in by default; later,
like `--from 22`, for recordings that open on menus). Only
videos already in the wheel's video folder count, not stills, placeholders or
parents' videos, so put the recordings in first. A wheel that has a Main Menu
video is left alone. A wheel with only one game video (a one-game wheel) gets a
longer part of that one clip, three times `--seconds` (22.5 seconds), or all
of it when it's shorter.

`--size` sets the video's size (640x480 by default; each clip keeps its shape
inside it, with black bars). Match it to the Main Menu theme the wheel uses.
A theme whose video fills the whole screen, like the blank theme `theme-fill`
installs (a 1024x768 video box with `forceaspect="both"`), stretches a 640x480
video over a 16:9 screen a third wider, black bars and all: use
`--size 1280x720` for it. A console theme with a 4:3 video box keeps 640x480.

```text
spindoctor generate-media menu-video --system "Handheld Electronic Games" --apply
spindoctor generate-media put-in --apply
```

For a wheel that gets the blank full-screen theme, make the video at 16:9 and
put it in first (`theme-fill` themes Main Menu entries that have a video):

```text
spindoctor generate-media menu-video --system "Sony PlayStation Vita" --size 1280x720 --apply
spindoctor generate-media put-in --apply
spindoctor theme-fill --system "Main Menu" --apply
```

Its Main Menu logo is a wheel picture like any other:
`wheel-pictures --system "Main Menu" --game "<wheel>"`. Add `--redraw` to draw
it again in another design after one was drawn and put in.

## Launch screens

While a game starts, RocketLauncher shows its launch screen (its *fade*), from
pictures in `<RocketLauncher>\Media\Fade\<wheel>\<game>`. `launch-screens`
makes two for each game that has none:

- **Layer 1**, `Layer 1.jpg`, the whole screen: a picture of the game, blurred
  and darkened so what goes over it stands out.
- **Layer 2**, over it: a see-through PNG with the game's wheel picture at the
  top and its box and cartridge (`Artwork3` and `Artwork4`) bottom left. The
  middle stays clear for RocketLauncher's loading bar (Layer 3), and the
  bottom right for its animation (Layer 4). A game with nothing to show still
  gets an empty one, so the wheel's own Layer 2 isn't drawn over its picture.

The picture is the game's own: its `Images\Backgrounds` picture, else its
still in the video folder, else the liveliest of four frames of its video
(this needs ffmpeg; `--frame SECONDS` picks the frame), else a plain blue
background. `--picture FILE` uses one picture of yours for every screen.
`--picture FOLDER` uses the folder's picture named like each game (its name or
title), and `<wheel>.png` for the wheel's own screen; the other games get their
own picture. `--art` picks other theme slots (`--art Artwork2`, or
`--art none` for no art), and `--no-logo` leaves the wheel picture out.

Layer 2's file name is the one RocketLauncher looks for: `Fade_Layer_2_Prefix`
in the wheel's `Settings\<wheel>\RocketLauncher.ini`, or in
`Settings\Global RocketLauncher.ini` when the wheel's says `use_global`. It is
`Layer 2` unless set; fade setups often set `Extra Layer 1 - Console`. A
Layer 2 under another name never shows. Both layers are made at
`Fade_Base_Resolution_Width` x `Fade_Base_Resolution_Height` (1920x1080
unless set), which RocketLauncher scales to the screen. The dry run says each
wheel's folder, Layer 2 name and size.

The wheel also gets its own screen, `_Default`, which RocketLauncher shows for
games without one of their own: a plain background with the wheel's Main Menu
logo. It is made only when the wheel has none in `_Default` or
`_Default\Horizontal`, and never with `--game`; `--no-wheel-screen` leaves it
out.

Games that have a Layer 1 picture are left alone, and so are clones without
one, which show their parent's (or the one the same batch makes for it).
`--overwrite` makes theirs too, and `put-in --overwrite` then replaces a layer
only where the game has one picture of that name, kept for `undo`. Where it
has another name, or several (RocketLauncher picks one of those at random),
replace it by hand. A screen goes in whole: when one of a game's layers can't
go in, its other one stays out too, so the batch's Layer 2 never lands over
the game's own background. Delete a layer from the staging folder to put in
only the other.

```text
spindoctor generate-media launch-screens --system "Nintendo 64"
spindoctor generate-media launch-screens --system "Nintendo 64" --apply
spindoctor generate-media put-in --apply
spindoctor generate-media launch-screens --system "Nintendo 64" --picture "D:\Pictures\N64 screens" --apply
```

`review.html` shows each screen as RocketLauncher puts it together, without
its loading bar. RocketLauncher shows launch screens only with fade on
(`Fade_In=true`, the Fade tab in RocketLauncherUI).

## Placeholders

HyperSpin plays its own `Media\Frontend\Video\No Video.flv` for every game with
no video. One new clip there covers the whole cabinet, with nothing to clean up:

```text
spindoctor generate-media placeholders --no-video-clip --apply
spindoctor generate-media put-in --apply
```

Placeholders per game carry its title: a "No video found" clip
(`--kind clip`) or a "No screenshot found" picture (`--kind picture`), for games
with neither a video nor a still.

```text
spindoctor generate-media placeholders --system "Sega Naomi" --apply
spindoctor generate-media remove --system "Sega Naomi" --apply
```

They, and drawn titles, are named in a `spindoctor-placeholders*.json` beside
them, with size and checksum. A file counts as a placeholder only while it still
matches. `audit`, `inspect`, `stats` and `fetch-media` go on counting those
games as missing, and `fetch-media`, `media-add` and `media-scan` replace a
placeholder without `--overwrite`. `doctor` reports what HyperSpin shows, so a
drawn title counts there. `remove` deletes only files that haven't changed;
`--kind drawn` removes drawn titles (GUI: **Remove placeholders…** and **Remove
the drawn pictures…**, under **More options**). `placeholders --redo` makes the
ones that are there again (GUI: **Make again the ones that are there**).

Real media that `fetch-media`, `media-add`, `media-scan --apply` or `put-in`
brings over a placeholder takes it out of the list, and their undo puts it back.
A file replaced some other way (copied in by hand, or by SpinDoctor 3.6 or
older) stays listed; `tidy` takes out the entries whose file is gone or isn't
the one SpinDoctor made any more, and leaves every file as it is:

```text
spindoctor generate-media tidy --all
spindoctor generate-media tidy --all --apply
```

Undo an import made with an older SpinDoctor before you tidy, if you still mean
to: afterward its placeholder would come back unlisted, as real media.

## Limits

- Recording sees what is on the primary monitor. A game that can't be captured
  comes out black and is not saved.
- Other programs' sound is recorded too: close them first.
- Copying staged files by hand works, with the `.json` beside them, but has no
  undo.
