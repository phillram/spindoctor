# CLI cheatsheet

Examples use `spindoctor` (pip); binary users use `spindoctor-cli`.
Use exact system/game names from your database. Commands below preview unless
otherwise noted. Add `--apply` only after reviewing the plan.
[Safety and all commands](commands.md).

## Discover and diagnose

```text
spindoctor --help
spindoctor commands
spindoctor systems
spindoctor doctor
spindoctor self-doctor
spindoctor tools-audit
spindoctor audit --system MAME --detailed
spindoctor audit --all --report D:\Reports\audit.csv
spindoctor inspect --system MAME --game 1942
spindoctor find-global "house of the dead"
spindoctor find-dupes --all --by-content
spindoctor find-misplaced
spindoctor find-orphan-media
spindoctor check-discs --all
spindoctor check-archive-ext
spindoctor mame-inputs --wheel "Driving Games" --report D:\Reports\mame-keys.csv
spindoctor verify --system MAME --dat D:\DATs\MAME.dat
spindoctor stats
spindoctor preview --all --output-dir D:\Preview --open
```

Content deduplication ignores recognized NES/FDS/SNES ROM headers, including
inside supported archives; it does not imply wrapper files are byte-identical.
`check-discs` also reads `.cue`/`.gdi` sheets and lists games a wheel shows
once per disc: [checking disc games](workflows.md#checking-disc-games).

## Systems and games

```text
spindoctor add-system "Nintendo Entertainment System"
spindoctor add-pc-system "PC Games"
spindoctor mainmenu show
spindoctor mainmenu sort alpha
spindoctor mainmenu set-order "D:\Main Menu order.txt"
spindoctor mainmenu set-order "D:\Main Menu order.txt" --apply
spindoctor wheel-start
spindoctor wheel-start --system MAME --set first
spindoctor game list --system MAME
spindoctor game sort --system MAME
spindoctor game remove --system MAME 1942
spindoctor rename --system MAME --game oldname --to newname
spindoctor clone --system MAME --game 1942 --to "1942 (variant)"
spindoctor batch-edit --system MAME --filter "genre=*Shooter*" --set "genre=Shooter"
spindoctor batch-edit --all --filter missing=genre --report no-genre.csv
spindoctor batch-edit --system MAME --from-csv details.csv
spindoctor curate --system MAME --action archive
```

`mainmenu set-order` reads one system per line (`#` lines are comments) and
keeps hidden wheels hidden. It stops if a name isn't on the menu or a wheel is
left out (`--rest end` keeps those at the end). A wheel added later goes last;
move it into place with `mainmenu reorder`.

`game remove` removes a database entry, not the ROM, so the next `update-db` or
`add-pc-system` adds the game again. `ignore add` keeps it off. For PC entries add
`--remove-pclauncher` to remove the launcher too. Close HyperSpin before
`wheel-start --apply`.

## Metadata and media

```text
spindoctor update-db --system MAME
spindoctor update-db --system "Sony Playstation 2" --game "Okami (USA)" --apply
spindoctor fetch-meta --system MAME --auto-best
spindoctor fetch-media --system MAME --types wheel,background,video
spindoctor match candidates --system MAME --game pacman
spindoctor match set --system MAME --game pacman screenscraper:1234
spindoctor fetch-steam-media --system "PC Games" --game Hades --steam-id 1145360
spindoctor media-scan D:\MediaPack --system MAME
spindoctor check-videos --all
spindoctor generate-media list --all
spindoctor generate-media wheel-pictures --system MAME
spindoctor generate-media record --system MAME --count 5
spindoctor generate-media placeholders --no-video-clip
spindoctor generate-media put-in
spindoctor generate-media undo
spindoctor generate-media undo --system MAME --game pacman
spindoctor generate-config
spindoctor theme-scan --keyword controller
spindoctor theme-apply D:\Packs\Buttons
spindoctor theme-fill --system MAME --default
spindoctor theme-fill --all --refit
```

`--auto-best` accepts ambiguous provider matches that are at least 60% alike, or
that ScreenScraper has under the same file name. Use per-game overrides for known
IDs, or skip ambiguity in unattended work. Zero-byte media is missing.
`generate-media` works offline and stages its files until `put-in`;
[guide](generate-media.md).

## Wheels and cabinet helpers

```text
spindoctor fav add MAME 1942 --apply
spindoctor fav sync --apply             # follow HyperSpin's favorites: new ones join, unmarked ones leave
spindoctor fav rebuild
spindoctor recent rebuild --limit 20
spindoctor stats-report
spindoctor stats-report build-wheel --limit 25
spindoctor scrub --stats --keep-game "Pac-Man" --backup-dir D:\Backups
spindoctor scrub --stats --system MAME --game "sf2*"
spindoctor install-tools --tool refresh-all --add-to-system Toolkit --apply
spindoctor install-tools --tool idle-tour --apply
spindoctor toolkit idle-tour --self-test
spindoctor toolkit hyperspin-4gb --apply
spindoctor install-tools --tool hyperspin-watchdog --apply
spindoctor toolkit hyperspin-watchdog --self-test
spindoctor introvideo list
spindoctor introvideo convert
spindoctor introvideo swap
spindoctor introvideo swap "Capcom Intro.mp4"
```

`fav add`, `fav remove`, `fav sync` and `install-tools` preview until
`--apply`. Power, display and LED-reset Toolkit actions are
live. See [helpers](standalone-tools.md), [idle tour](idle-tour.md) and
[HyperSpin watchdog](hyperspin-watchdog.md).

## Lighting and guns

```text
spindoctor ledblinky --help
spindoctor ledblinky setup --all-steps
spindoctor ledblinky undo
spindoctor ledblinky audit
spindoctor ledblinky lwax cute --list
spindoctor ledblinky lwax cute --theme cute_koi_moonlight
spindoctor ledblinky lwax batch
spindoctor ledblinky lwax flash-check D:\Animations
spindoctor lightgun detect
spindoctor lightgun audit
spindoctor lightgun configure --system "Sega Naomi"
```

LWAX files are unsigned, and LEDBlinky plays them as they are; saving one through
its Animation Editor adds a signature. Flash scoring is descriptive, not a medical/photosensitivity guarantee.

## Launch tests

```text
spindoctor test --system MAME --count 3
spindoctor test --system MAME --count 3 --with-hyperspin --apply
spindoctor test --resume
spindoctor test --only-failed
spindoctor test --recover
```

Tests launch real games only with `--apply` on Windows. Recovery acts on an
unfinished run, and `--resume` tests the games it has left. See [test safety and reports](workflows.md#launch-tests).

## Backup, migration and cleanup

```text
spindoctor backup create --target E:\Backups --include settings,databases
spindoctor backup list --target E:\Backups
spindoctor backup info --backup E:\Backups\<backup-folder>
spindoctor backup restore --backup E:\Backups\<backup-folder>
spindoctor backup sidecar list
spindoctor diff E:\Backups\<backup-folder>
spindoctor migrate --target E:\Cabinet --keep-source --verify
spindoctor fix-paths --from D:\Arcade --to E:\Cabinet
spindoctor cleanup categories
spindoctor cleanup audit
spindoctor cleanup run --include metadata-cache
spindoctor find-orphan-media --all --apply
```

Replace `<backup-folder>` before running. [Recovery syntax varies by command](workflows.md#recovery-from-mistakes);
cleanup/deletion is not automatically undoable.

## Configuration

```text
spindoctor config init
spindoctor config show
spindoctor config verify-credentials
spindoctor config set default_metadata_source auto
spindoctor config system set "MAME (Vector)" --rom-path J:\Games\MAME
spindoctor config game-override set "PC Games" Hades --steam-app-id 1145360
```

Configuration changes save immediately. `config show` hides passwords and keys;
check its output for user names and private paths before you publish it.
