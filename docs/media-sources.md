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

`auto` (the default) uses ScreenScraper and TheGamesDB as configured; `both`
asks ScreenScraper and fills its gaps from TheGamesDB.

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
into empty slots (`--undo` takes the last import out again). A file named after a
game goes to that game; other names are matched with their tags left out, then to
the closest name above `match_threshold`.

A slot occupied by another supported extension is a replacement too, for example
a JPEG wheel when `Mario.png` already exists. It is not imported by default.
With overwrite enabled, the existing slot filename is retained and backed up for
undo; HyperSpin reads the image's content even when its encoding changes.
New import records store absolute paths so undo works from another working
directory. Older records with relative paths still need their original directory.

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
