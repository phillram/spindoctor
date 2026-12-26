# Documentation

Current functionality is documented here; [release history](../CHANGELOG.md)
is a dated record.
CLI examples use `spindoctor` (pip); Windows binaries use `spindoctor-cli`.

| Task | Guide |
|---|---|
| Install | [Windows binaries](windows-binaries.md), [Python/source](installation.md) |
| Configure an existing cabinet | [First-time setup](setup.md), [configuration](configuration.md) |
| Navigate the app | [GUI pages and screenshots](gui.md) |
| Find a command | [Cheatsheet](cli-cheatsheet.md), [generated command reference](commands.md) |
| Refresh, back up, migrate or undo | [Workflows](workflows.md) |
| Download logos, videos and tags | [Media and metadata sources](media-sources.md) |
| Put in ScreenScraper media fetched with Skraper | [Media from Skraper](media-sources.md#media-from-skraper) |
| Make missing wheel pictures, videos and screenshots | [Generate missing media](generate-media.md) |
| Install wheel refreshers and Toolkit helpers | [Standalone tools](standalone-tools.md) |
| Configure synthetic-wheel art and sound | [Synthetic-wheel media](synthetic-wheel-media.md) |
| Put several programs on one wheel | [Combined wheels](combined-wheels.md) |
| List a multi-disc game once and change discs | [Multi-disc games](multi-disc-games.md) |
| Tour consoles while idle | [Idle tour](idle-tour.md) |
| Keep HyperSpin running all day (white screen with a grey "!") | [HyperSpin watchdog](hyperspin-watchdog.md) |
| Show or skip consoles' start-up logos | [Start-up logos](start-up-logos.md) |
| Make LEDBlinky button animations and check them for flashing | [LED animations](led-animations.md) |
| Keep archived games unpacked after their first start | [Unpacked games](xbox.md#unpacked-games), [games kept unpacked](xbox.md#games-kept-unpacked) |
| Run Xbox games | [Cxbx-Reloaded](xbox.md) |
| Run old, vertical and ported PC games on Windows 10 | [PC games](pc-games.md) |
| Run Nintendo 3DS games | [Azahar](nintendo-3ds.md) |
| Run Nintendo DS and DSi games | [melonDS](nintendo-ds.md) |
| Run DSiWare (Nintendo DSi download games) | [RetroArch's melonDS DS core](nintendo-dsi.md) |
| Play Wii games made for the remote held sideways | [Dolphin](nintendo-wii.md) |
| Run Nokia N-Gage and N-Gage 2.0 games | [EKA2L1](nokia-ngage.md) |
| Run PlayStation 2 games | [PCSX2 2.x](playstation-2.md) |
| Run Atari Jaguar games | [BigPEmu](atari-jaguar.md) |
| Run Sega Dreamcast, Naomi and Atomiswave games | [Flycast](sega-dreamcast-naomi.md), [Demul](sega-dreamcast-naomi.md#naomi-and-atomiswave-in-demul) |
| Set up arcade wheels (a MAME wheel of its own, Model 2, Supermodel, ZiNc, Daphne) | [Arcade emulators](cabinet-architecture-reference.md#arcade-emulators) |
| Run PlayStation Vita games | [Vita3K](playstation-vita.md) |
| Run original Nintendo 64DD disks | [Project64's 64DD build](nintendo-64dd.md) |
| Run home-computer games from a panel (Apple II, SAM Coupe, Commodore 64, Camputers Lynx, Sharp X68000) | [Home-computer wheels](computer-wheels.md) |
| Configure guns or controllers | [Light guns](lightgun.md), [DS4Windows example](controller-input.md), [PS4 pads with HidHide](ps4-pads.md) |
| Start pinball programs | [Future Pinball, Visual Pinball X and Pinball Arcade](pinball.md) |
| Show Vectrex games' colour overlays | [Vectrex overlays in MESS](vectrex-overlays.md) |
| Diagnose failures | [Troubleshooting](troubleshooting.md), [files and storage](spindoctor-files.md) |
| Share diagnostics safely | [Privacy](privacy.md) |
| Understand cabinet formats | [Cabinet integration reference](cabinet-architecture-reference.md) |
| Upgrade an older installation | [From 1.x](migrating-from-1.x.md), [legacy OS migration](windows-10-migration.md) |
| Develop or package | [Architecture](architecture.md), [testing](testing.md), [builds](../build/README.md), [scripts](../scripts/README.md) |

SpinDoctor manages an existing HyperSpin/RocketLauncher library. It does not
install the frontend/emulators or supply games, BIOS or hardware drivers.
