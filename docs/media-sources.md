# Media and metadata sources

Where `fetch-media` and `fetch-meta` get game media and tags, and how to choose
them with `--source` (or `default_metadata_source`).

| Source | `--source` | Needs | Gives |
|---|---|---|---|
| ScreenScraper | `screenscraper` | A user login and an issued developer ID (Setup) | Wheel logos, box art, screenshots, videos, themes, sounds, tags. The only source of console videos and of themes; a daily allowance per user |
| TheGamesDB | `thegamesdb` | An API key | Logos, box art, screenshots, banners, tags. About a thousand requests a month per key |
| LaunchBox Games Database | `launchbox` | `spindoctor launchbox-db update --apply` once (about 100 MB) | Clear logos, box art, screenshots, title screens, fanart; year, developer, genre, rating, players. Lookups are local |
| libretro-thumbnails | `libretro` | Nothing | Box art, screenshots and title screens for every system; logos for some. Matched by No-Intro / Redump file name; no tags |
| ArcadeDB | `arcadedb` | Nothing | Arcade games by MAME set name: gameplay videos, in-game, title, flyer and cabinet pictures; title, maker, year, genre, players |
| Steam store | `fetch-steam-media` | Nothing | Videos, screenshots, backgrounds, header art and clear logos (wheel; the header banner when a game has no logo Steam names, or its logo shows nothing) for PC games, one game at a time |

`auto` (the default) and `both` ask ScreenScraper and fill its gaps from TheGamesDB.
With a login for only one of them, they use that one. Each run starts by saying which
source it asks. When one of them fails, the run says so and uses the other's answer,
which isn't cached: run it again once the failed one works to fill in the rest.

A run stops when every other game would end the same: at the first answer that
refuses the login or says the allowance is used up, or after three games in a row
without a connection. The games it didn't get to are listed as not looked up, and the
exit code is 1. `--no-cache` asks the source again and saves the new answers.

Both commands decide the same way which game a ROM is:

- An ID you saved for the game (`config game-override`, or the ID boxes in the app)
  comes first, also over an earlier skip, and its source is asked first. With `both`,
  the other source only fills gaps, and only for a game with a like title. The run
  says so when a saved ID has nothing, or is for a source it doesn't ask.
- A match you chose, or skipped, before is used again (`match_cache`).
- A best match of at least `match_threshold` (or `--threshold`) is used.
- Below that, a run in a terminal asks (`interactive_matching`, `--interactive`),
  also when there is only one candidate. `--auto-best` takes the best match and
  lists it, unless it is below 60% like both the file name and the game's
  description: then it leaves the game out and lists that. A game ScreenScraper has
  under the same file name, such as a MAME set, is taken however different its title
  looks. `--skip-ambiguous` leaves the game out and lists its closest matches with
  their IDs, so you can save the right one.

`fetch-meta` looks up games with an empty field, and fills only the empty ones. With
`--all-games` it looks up every game and sets the maker, year, genre, rating, and
players to what the source has, over an older value too. It lists each value it
replaces with the new one, so look at the preview before `--apply`.

A download that isn't what its slot holds (an error page, `NOMEDIA`, a picture for a
video, half a ZIP) counts as failed and replaces nothing. What a file is decides, not
its name: an FLV named `.mp4` is kept.

Every source's wheel logos come at their own size (LaunchBox's from about 150 to
over 8,000 pixels wide), and HyperSpin shows wheel pictures at their natural size.
So `fetch-media` trims a downloaded logo's transparent margins and fits it to the
usual size of the wheel's other pictures (400x175 when it has fewer than five),
enlarging a small one at most twice; `--no-fit` keeps logos as they come. This
needs Pillow, which the Windows builds include.

Some videos set an H.264 header flag (`constraint_set5`) that HyperSpin's player
shows black, with the sound playing; ScreenScraper has such clips of PlayStation
Vita and Commodore 64 games. `fetch-media`, `media-add`, `media-scan --apply` and
`generate-media put-in` clear it with ffmpeg as the video comes in, copying the
streams (nothing is re-encoded). `check-videos --all` finds the ones already in
HyperSpin's media ([troubleshooting](troubleshooting.md#media-and-wheels)).

## Staging a batch, looking at it, putting it in

```text
spindoctor fetch-media --system "Nintendo DS" --types wheel --source launchbox,libretro --output-dir D:\Staged --apply
spindoctor preview --system "Nintendo DS" --media-dir D:\Staged --output-dir D:\Preview --format both
spindoctor media-scan "D:\Staged\Media\Nintendo DS" --system "Nintendo DS" --types wheel --apply
```

`--output-dir` keeps the downloads out of HyperSpin's folders. `preview --media-dir`
shows only what that folder holds, and `media-scan --apply` copies the matched files
into empty slots (`--undo` takes the last import out again). Without `--apply` it
lists each file, the game it would go to, and what it would replace. A file named after a
game goes to that game; other names are matched with their tags left out, then to
the closest name above `match_threshold`.

A slot occupied by another supported extension is a replacement too, for example
a JPEG wheel when `Mario.png` already exists. It is not imported by default.
With overwrite enabled, the existing slot filename is retained and backed up for
undo; HyperSpin reads the image's content even when its encoding changes.
New import records store absolute paths so undo works from another working
directory. Older records with relative paths still need their original directory.

Undo takes out only what the import put in. A file you changed or replaced
since is left alone and named, and a copy of the one the import had replaced goes
to `media_imports/<record>.kept` in SpinDoctor's folder. It also stays in the
import's record: take your own file away and undo that import again to get the
replaced one back. When a newer import put the file there, undo names that import;
undo it first. Records made by older
versions don't say what each file holds: a copy that no longer matches the file
it was made from then goes to that `.kept` folder too, not deleted, and a moved
file goes back to where it came from.

## Media from Skraper

[Skraper](https://www.skraper.net/) is ScreenScraper's own scraping app. It brings
its own developer key, so a ScreenScraper member login is enough, while the
`screenscraper` source needs an issued developer pair
([troubleshooting](troubleshooting.md#metadata-and-scraping)). Skraper only saves
files; `media-scan` puts them in HyperSpin's slots.

- **Where it saves:** Skraper's first-run setup saves its media and a list file
  inside each system's game folder, where HyperSpin doesn't look. Set every output of
  each system, the list too, outside the game folders and HyperSpin's `Media`: a
  folder per wheel, named like the wheel (`D:\Skraper\Output\Nintendo DS`), holding a
  folder per media type named after its slot (below). The system's game folder stays
  the wheel's real one; Skraper only reads it. Nothing then reaches HyperSpin before
  you have looked at it, and `media-scan` fills only empty slots, with `--undo`.
- **Names:** Skraper names each file after the game file. RocketLauncher finds a
  game's file by its name on the wheel, so the names are the same and each file goes
  to the game named exactly like it. Games kept one to a folder work too when the file
  inside has the game's name.
- **Videos:** ScreenScraper's plain video can be a whole playthrough (on a real
  cabinet some Apple II videos ran 98 minutes). Choose its normalized video instead:
  short clips of about 30 seconds.
- **Arcade wheels:** a cabinet with a wheel per arcade board can scrape those games
  through Skraper's MAME system, which names files by MAME set name. Sort its output
  into a folder per wheel by the wheels' set names first: `media-scan` matches a
  folder against one wheel.
- **The allowance:** a big run stops part-way when the day's ScreenScraper allowance
  runs out. Run the rest another day.
- **Its settings file** (`skraper.config.json`) holds your ScreenScraper login and
  password: keep it out of bug reports and shared logs ([privacy](privacy.md)).

| Skraper media | Folder name | HyperSpin slot |
|---|---|---|
| Video (normalized) | `Video` | `Media\<wheel>\Video` |
| Wheel logo | `Wheel` | `Media\<wheel>\Images\Wheel` |
| Box front | `Artwork1` or `Box` | `Media\<wheel>\Images\Artwork1` |
| Title screen | `Artwork2` or `Titles` | `Media\<wheel>\Images\Artwork2` |
| In-game screenshot | `Artwork3` or `Snaps` | `Media\<wheel>\Images\Artwork3` |
| Fan art | `Backgrounds` | `Media\<wheel>\Images\Backgrounds` |

`media-scan` takes a file's type from the deepest folder name it knows (`video` and
`Video` alike). A picture in a folder with another name is "unknown type" and stays
out, and a folder named `Artwork` reads as backgrounds. Skraper's list file isn't
needed: `media-scan` skips it.

### Checking a run, then putting it in

HyperSpin plays H.264 video with AAC sound. Most ScreenScraper clips are, but on a
real cabinet more than 100 of about 2,200 clips from Skraper had MP3 sound, which
HyperSpin plays silent, and a few had HEVC or MPEG-4 Part 2 video. So list each
video's codecs before `--apply` with ffprobe, which SpinDoctor uses too (in
PowerShell, with `ffprobe.exe` on `PATH`):

```powershell
Get-ChildItem "D:\Skraper\Output\Nintendo DS\Video" -Filter *.mp4 | ForEach-Object {
  "{0}: {1}" -f $_.Name, ((& ffprobe -v error -show_entries stream=codec_name -of csv=p=0 $_.FullName) -join ", ") }
```

A good clip shows `h264, aac`. For `mp3` sound, copy the picture and convert the
sound, as `fetch-media` does with its own downloads:
`ffmpeg -i "Game.mp4" -c:v copy -c:a aac -b:a 128k "D:\Fixed\Game.mp4"`. For `hevc`
or `mpeg4` video, encode the picture too:
`ffmpeg -i "Game.mp4" -c:v libx264 -profile:v main -pix_fmt yuv420p -c:a aac -b:a 128k "D:\Fixed\Game.mp4"`.
Then put the fixed copy in place of the one in Skraper's folder. Look at the wheel
logos too: a few are dark lettering that hardly shows on a dark wheel. Move any you
don't want out of the folder.

```text
spindoctor media-scan "D:\Skraper\Output\Nintendo DS" --system "Nintendo DS"
spindoctor media-scan "D:\Skraper\Output\Nintendo DS" --system "Nintendo DS" --apply
spindoctor check-videos --system "Nintendo DS"
```

The dry run says where each file goes: `matched` files fill empty slots,
`replacement` files are for slots already filled and stay out, and `unmatched`
files name no game on the wheel. `--apply` copies the matched files in (Skraper's
folder keeps its own) and clears `constraint_set5` as they come in (above);
`media-scan --undo` takes the import out again. Then `check-videos` lists any of the
wheel's videos HyperSpin shows black, such as ones that came in while ffmpeg
couldn't be found, and any it can't play or plays silent.

## Several sources in turn

A comma list asks the sources in that order, each filling what the ones before it
lack:

```text
spindoctor fetch-media --system "Nintendo DS" --types wheel --source launchbox,thegamesdb
spindoctor config set default_metadata_source launchbox,thegamesdb
```

- The first source whose best match clears `match_threshold` supplies the game.
  A later source fills empty media slots and tags only when its own match clears
  it too, so a poor match never adds the wrong game's logo.
- In `fetch-media`, sources after the first that has every type a game is missing
  aren't asked for that game. Put sources with a monthly allowance last: they are
  used only for what the others don't have.
- `fetch-meta` asks every source in the list.

## LaunchBox Games Database

LaunchBox publishes its whole games database as one `Metadata.zip`, rebuilt daily,
with no account or key. SpinDoctor keeps a copy and an index of it in
`~/.spindoctor/launchbox`, and only the images `fetch-media --apply` downloads go
over the network.

```text
spindoctor launchbox-db update
spindoctor launchbox-db update --apply
spindoctor launchbox-db status
```

`update` says what it would download; `--apply` downloads only when LaunchBox has
published a newer file (`--force` always), then rebuilds the index (a minute or two).

- **Wheels and platforms:** a wheel named like a LaunchBox platform ("Nintendo DS",
  "Sega Genesis") needs nothing. SpinDoctor knows common other names, for example
  "Nintendo Famicom" (Nintendo Entertainment System, then Famicom Disk System) and
  "Sony Playstation Minis" (Sony PSP Minis, then Sony PSP). Set your own, in order:
  `spindoctor config system set "My Wheel" --launchbox-platform "Sony PSP"`.
- **Names:** a game matches on its title without region tags, punctuation, accents or
  a trailing ", The", or on one of LaunchBox's alternate names; otherwise on the
  closest title above `match_threshold` that has the same numbers (Roman numerals and
  the words zero to twenty count), so a sequel never takes its first game's logo
  ("Cake Ninja" isn't "Cake Ninja 2", "Season One" isn't "Season Two", "Jewel Quest 4"
  is "Jewel Quest IV", "Season 2" is "Season Two"), and, below 0.9, has every word of
  the shorter title ("Cake Ninja" isn't "Cake Mania"). LaunchBox lists arcade games by
  title, not by MAME set name, so MAME-style wheels rarely match.
- **Images:** Clear Logo → wheel, Box - Front → artwork, Screenshot - Gameplay → snap,
  Screenshot - Game Title → title, Fanart - Background → background. The ROM's
  region picks the image region (USA → North America, then World). LaunchBox has no
  videos or themes HyperSpin can use.
- **Logos from another version:** when the matched entry has no Clear Logo, the
  wheel logo comes from the same game on another platform (a Vita game's PS4, PS3,
  Switch or PC entry), as a game's logo is the same everywhere. Only the logo: box
  art and screenshots stay the matched entry's own. The other entry must have the same
  title and a developer or publisher in common (spelling aside: "Sanuk Games SARL" is
  "Sanuk Games", "The Digital Lounge" is "Digital Lounge"), so a different game with
  the same title (a 1990 Commodore 64 "Bastion") never lends its logo; an entry with
  no developer or publisher is never used. The wheel's own platforms come first, then
  the same platform maker (Sony for a Vita wheel), then the ROM's region, then the
  nearest release year. `fetch-media` says "logo of the … version" for each one, `-v`
  as each game resolves, and `--report` has a `wheel_borrowed_from` column.

## libretro-thumbnails

The libretro project keeps thumbnails for every game in No-Intro / Redump naming,
one GitHub repository per system (`github.com/libretro-thumbnails`), with no key or
allowance. `thumbnails.libretro.com` serves the same files but answers 404, so
SpinDoctor takes them from `raw.githubusercontent.com`.

```text
spindoctor fetch-media --system "Nintendo DS" --types artwork,snap,title --source libretro
spindoctor fetch-media --system "Nintendo DS" --types wheel --source launchbox,libretro,thegamesdb
```

- **Folders:** Named_Logos → wheel, Named_Boxarts → artwork, Named_Snaps → snap,
  Named_Titles → title. Many systems have no Named_Logos folder (the DS hasn't),
  so libretro mostly fills box art and screenshots.
- **Wheels:** SpinDoctor knows the repositories for common wheel names, then tries
  "<Maker>_-_<Rest>" ("Atari Jaguar" → `Atari_-_Jaguar`). Set your own, in order:
  `spindoctor config system set "My Wheel" --libretro-system "Nintendo - Nintendo DS"`.
- **Names:** the game's own file name first (libretro writes `&*/:` and similar
  characters as `_`), then the same title with other tags (the closest tags win),
  then the closest title above `match_threshold` with the same numbers, as for
  LaunchBox. Arcade sets named by MAME short
  name (`pacman`) don't match.
- **Requests:** one GitHub API call per system lists its files, saved in
  `~/.spindoctor/libretro` for `metadata_cache_ttl_days`. GitHub allows 60 such calls
  an hour without an account; when the list isn't available (or, like MAME's, is
  too big for one call), exact file names are checked one request each instead.

## ArcadeDB

ArcadeDB (`adb.arcadeitalia.net`) describes every MAME machine by its set name,
with no key: a short gameplay video, in-game, title, flyer and cabinet pictures,
and title, maker, year, genre and players. It is the free source of videos for
arcade wheels.

```text
spindoctor fetch-media --system MAME --types video,snap,title --source arcadedb
spindoctor fetch-media --system MAME --types video,wheel --source arcadedb,thegamesdb
```

- **Names:** only games named like a MAME set (`pacman`, `sf2ce`: lowercase letters,
  digits and `_`) are asked, so a console wheel sends nothing. A clone without its
  own media gets its parent's.
- **Slots:** the SD video → video (the HD one is the second choice with
  `--pick-media`), in-game → snap, title → title, flyer (else cabinet) → artwork.
  ArcadeDB has no wheel logos: its marquees are photos of the cabinet's sign.
- **Requests:** one per game, at most one a second, and kept in the metadata
  cache like the other scrapers' answers.
