# Troubleshooting

Start with `spindoctor --version`, `doctor` and the failing command's `--help`.
Binary users substitute `spindoctor-cli`. Review Output and the relevant log
before retrying an Apply. [Recovery](workflows.md#recovery-from-mistakes) is
command-specific; do not delete manifests to silence errors.

## Install and GUI

| Symptom | Check / action |
|---|---|
| EXE flashes and closes | `spindoctor.exe` is GUI; run `spindoctor-cli.exe` in a terminal. Old releases used different names. |
| Command not found | Activate your Python environment, check Scripts/PATH, or use `python -m spindoctor.cli`. |
| GUI says worker/binary missing | Replace an old/mixed install with the current self-contained EXE. No helper EXEs are required. |
| Win7 API/entry-point error | Use Win7 download and SP1, not the modern bootloader. |
| SmartScreen/quarantine | Verify release origin and checksum. Do not disable protection globally. |
| TLS/SSL failure | Check clock, trusted certificates, proxy and current compatible release. Do not bypass certificate verification. |
| Second GUI refuses to open | Bring the first instance forward. `gui.lock` remaining after a crash is harmless; the OS lock is released. |
| Rejected config path | Create/select the actual existing folder, then save again. |
| Cramped screen | Hide Output/help text or reduce View UI scale; pages scroll. |
| Unwanted GitHub update checks | Set `SPINDOCTOR_NO_UPDATE_CHECK=1` before launch. |
| Startup task access denied | Inspect Task Scheduler permissions/policy and the exact error; elevate only if your policy requires it. |
| “Windows cannot find '…\spindoctor-gui.exe'” at log on, once per command | A logon task still runs the EXE from before an upgrade. Open the current SpinDoctor once: it points the wheel refresh and intro video tasks at itself and says so in Output. |
| The wheel refresh or intro video task does nothing at log on, and the Windows user name (or SpinDoctor's folder) has an accent, such as `C:\Users\José` | Versions up to 5.0.0 wrote the task's scripts in an encoding Windows doesn't read, so it looked for a folder that isn't there. Open the current SpinDoctor once: it rewrites them and says so in Output. Running from source, click **Turn on** or **Update** for that login task on the Custom Wheels or Intro Video page, or run `autorefresh schedule --apply` or `introvideo install-autorun --apply`. |

## Library and launch routing

| Symptom | Check / action |
|---|---|
| ROM folder has no database | Preview `add-system` with the exact folder/system name. |
| `add-pc-system --verbose` stops at once with "No such option '--verbose'" | Older versions passed `--verbose` on to `add-system`, which has no such option. Use a current release, or run it without `--verbose`; with `--apply` the PC overrides were saved before it stopped, so running it again is safe. |
| `update-db` wants to add files you keep off the wheel (a multi-disc game's Disc 2, a light-gun game listed on the gun wheel) | It adds every ROM file that has no entry, except, in a current release, a disc file an `.m3u` in its folder plays as part of another game ([playlists](workflows.md#one-entry-per-game)). Add only the new games with `update-db --system <System> --game "<file name without extension>"` (repeat `--game` for more); a name that matches no file is reported and the command exits 1. Run it without `--apply` first to see the list. |
| A wheel shows one game once per disc, disk or side ("Disc 1", "Disc 2", "Side B") | `check-discs` lists those games per wheel and says how to show each once, with an `.m3u` playlist or the boot disc's entry: [one entry per game](workflows.md#one-entry-per-game). |
| Main Menu XML parse error | Back up the file, fix malformed XML or restore a known-good version. Do not save an empty replacement over it. |
| The `add-pc-system` dry run says "would write N INI(s)" for every game, though the PCLauncher INIs are there | Older versions counted every game. `--apply` keeps an existing INI unless `--overwrite-pclauncher` is given, and says "kept N existing INI(s)"; a current release's dry run says the same. |
| Games are gone from a PC wheel, or start a settings tool, after **Scan for new and missing games** (before: **Scan and add new games**) or `add-pc-system` | Versions up to 3.12.0 removed games that have no folder of their own, such as Doom mods, with their launch files, and could pick `Config.exe` or an uninstaller. **Metadata & Media → Databases and backups → Restore the game list…** brings the list back; the launch files in `Modules\PCLauncher\<System>` have to come from a backup of your own. `pc-fix-exe` corrects a wrong program. A current release removes no game unless `add-pc-system` is given `--remove-missing` (in the GUI, unless you tick **Also take off the games whose program is gone**). |
| A PC game lost its `Parameters`, `ExitMethod`, or `FadeTitle` after **Scan and add new games** with Overwrite on an older version, or `--overwrite-pclauncher` | Older versions wrote the whole PCLauncher INI again, without a backup, so the settings have to come from a backup of your own. A current release changes only `Application` and `WorkingFolder`, after a backup. |
| A game doesn't start, or is gone from Favorites and Most Played, after it was renamed | Older versions also renamed a PC game's install folder, and left the old name in favorites, play statistics, `Games.ini`, and module settings. `rename --undo <manifest>` (`rename --list-manifests` lists them) puts the old name back; then rename it again with a current release: [renaming a game](workflows.md#renaming-a-game). |
| A ROM wheel finds no games, or starts them with PCLauncher, after **Scan for new and missing games** (before: **Scan and add new games**) or `add-pc-system` | Older versions saved PC settings for any system; a current release refuses one that RocketLauncher starts with another emulator, that has ROM settings of its own, or that holds ROM files. `config system list` shows them (`emulator` is `PCLauncher`). `config system clear "<System>"` removes all of that system's overrides, so note your own first and set them again. |
| No ROMs found | Check extensions, system overrides and effective RocketLauncher `Rom_Path`, including shared/relative/multiple folders. |
| Games added by `update-db` (or `add-pc-system`, `pc-rename`) show as "Pokemon Xd", "Warioware" or "Persona 3 Fes" | Older versions lowered every letter but the first of each word. A current release keeps the file name's own capitals. Entries made before stay as they are: correct their `<description>` in the wheel's XML, or remove them with `game remove` and run `update-db` again. |
| `update-db --apply` brings back games hidden by commenting out their entry (`<!-- <game name="…"> … </game> -->`, as older builds, HyperList and hand edits do) | Older versions didn't count a commented-out entry, so its file looked missing from the list and got a new entry. A current release leaves such a game out and says how many on their own line (with `--game`, by name); `add-system` and `add-pc-system` do the same. `audit` counts them as "Hidden by a commented-out entry", not as ROMs not in the database, and `audit --detailed` lists them. Entries added before stay: remove them with `game remove`. To list a hidden game again, remove its comment marks. |
| New games on a PC wheel show as "Doom II - Hell On Earth", "AVoid" or "I Want", or a bracket inside a word is split off ("Deadliest Dem (o(li) Ti)on") | Older versions raised the first letter of every word of a new game's `<description>`, which suits ROM file names but not PC titles taken from install folders and shortcuts, and took any bracket for a "(USA)"-style tag. A current release keeps the title as written on PC systems (`title_strategy`, `recursive_scan` or `emulator: PCLauncher` in the system's `system_overrides`, which `add-pc-system` sets), and a bracket counts as a tag only after a space or another tag. Entries made before stay as they are: correct their `<description>`, or remove them with `game remove` and run `update-db` again. |
| RocketLauncher says it can't find a game whose file is in the ROM folder | Its file type isn't in `Rom_Extension` for the emulator (X68000 disks as `.dim`/`.hdm`, Super Famicom games as `.sfc`). `doctor`'s **ROM paths** check names the types and the `[section]` and file RocketLauncher reads them from. `doctor --apply` (or **Diagnostics → Make safe repairs** with **Apply changes** on) adds the types SpinDoctor knows for that system to the end of the list, backing the file up first; games that launch today keep launching the same way. A section in `Global Emulators.ini` that other systems share gets only types every one of them takes; add the rest by hand, or give the system its own `[<emulator>]` section with `Rom_Extension`.
| ROMs launch but audit misses them | Use a current release; audit now honors configured RL ROM paths and game overrides. Confirm configuration points at that RL install. |
| Content dupes have different sizes/SHA1s | Recognized NES/FDS/SNES ROM headers are ignored for content pairing. Wrapper equality is not required. |
| After `update-db` the new games are at the bottom of an A-Z wheel, or the whole list changed (CRLF became LF, a new `<?xml …?>` line, `<genre/>` for `<genre></genre>`) | Older versions re-wrote the whole file when they added games. A current release writes each new `<game>` into the file as it is, in its own newline and indent style, at its A-Z place when the list is in A-Z order (a stray entry or two is allowed), and changes only `<lastlistupdate>` besides. A list in its own order gets new games at the end; `game sort` sorts it. A save that only changes existing games' fields (`fetch-meta`, `batch-edit`) now writes just those fields' text the same way. Removing, moving, renaming or hiding a game (`game remove`, `game sort`, `rename`) still re-writes the list. |
| No game starts on any wheel, and RocketLauncher says “Cannot find …\RocketLauncherUI\Databases\…xml” | `Settings\RocketLauncher.ini` is damaged or names RocketLauncherUI as the front end. Run `spindoctor rl-settings` to see what is wrong, close HyperSpin, then `spindoctor rl-settings --restore --apply` puts back the copy saved at the last rebuild of Favorites, Recently Played or Most Played. In the GUI: **Diagnostics → Restore RocketLauncher settings**, with **Apply changes** checked (unchecked, it only shows what it would put back). With no copy, restore the file from a backup. |
| A game's play time went blank or stopped counting, and it ranks too low in Most Played | RocketLauncher wipes a game's saved time when the game fails to start. Close the game, then run `spindoctor play-times --apply`, or in the GUI **Diagnostics → Fix lost play times** with **Apply changes** checked. It changes RocketLauncher's `Lib\Statistics.ahk` so this can't happen again, and sets blank times to 0; time already lost can't be brought back. Run it again after updating RocketLauncher. `play-times --undo --apply`, or **Undo** in History, puts the files back as they were. |
| “Cannot find Rom” | Check actual stem, allowed extensions, per-game emulator and every effective ROM path. |
| A CD game won't start, or plays without its music, and chdman stops on its `.cue` or `.gdi` | The sheet may name a file that isn't there (one was renamed), give a name with spaces without quotes, list another number of tracks than a `.gdi` says, or list tracks past the end of a cut-short `.bin`. `check-discs` reads every sheet in the wheel's folders and names the file: [checking disc games](workflows.md#checking-disc-games). |
| One game never starts: RocketLauncher says “No romName/dbName was supplied to RocketLauncher.exe” (a game named `0x0`, `0`, `00` or `0.0`) | RocketLauncher (AutoHotkey 1.1) takes a game name that AutoHotkey reads as the number 0 as no name at all, though HyperSpin passes it: `0`, `00`, `0x0`, `0X00`, `0.0`, `.0`, `0.`, `-0`, `+0`, `0.0e5`, with or without spaces around it. Rename the game: its `name=` in the database XML, its ROM file (a PC game's PCLauncher INI and `[section]`) and its media, e.g. `0x0` to `0x0 (Doom II)`, and keep its `<description>`, which the wheel shows. `doctor`'s **Game names read as 0** check lists such names, and `update-db`, `add-system` and `add-pc-system` warn when they add one. `0x1`, `1`, `0e5` and `0x` are names like any other. |
| “You do not have a RocketLauncher module for …” | RocketLauncher looks in a module folder named after the emulator entry. An entry that shares a module needs `Module=..\<folder>\<module>.ahk`: [two builds side by side](xbox.md#two-builds-side-by-side). |
| ScummVM: “Cannot find …\scummvm.ini”, or a game won't start | The ScummVM module reads ScummVM's game list from `CustomConfig` under `[Settings]` in its module INI (relative to the RocketLauncher folder), else from `%APPDATA%\ScummVM\scummvm.ini`. Each game's target (its `TargetName`, else its name) needs a section there whose `path=` is the game's folder; after a drive change those paths still name the old drive. `doctor`'s "ScummVM game list" check finds both. |
| Casual Games cannot locate program | Check `gamePath`, executable naming/fallback folder and matching placeholder; unrelated `.txt` files can match accidentally. |
| PCLauncher: “There was an error waiting for the window” for a game with a Japanese (or other non-English) window title | RocketLauncher matches `FadeTitle` byte for byte in the PC's ANSI code page, so the INI must keep the title's original bytes (Shift-JIS for most Japanese games; they look like `‚a‚`‚s` on a Western PC). An editor that saved the INI as UTF-8 replaced them with `�`, and `doctor`'s **PCLauncher INI text** check lists those values. Copy the line back from a backup or the module's original INI, or retype it in an editor saving in the ANSI code page. |
| PCLauncher: a PC game never starts and the screen stays on the frontend, or Windows says “System Error … was not found”, or AutoHotkey says “Failed attempt to launch program or document” | `doctor`'s **PC game programs** check reads the programs PCLauncher starts (`Application`, `PreLaunch`, `PostLaunch`, `PostExit`, each key from the game's own INI, then `<System>.ini`, then `PCLauncher.ini`). A program that needs a DLL that isn't there ends at once (exit code `0xC0000135`) with Windows' “System Error” box, also when RocketLauncher starts it, and on a cabinet that box can open behind the frontend. The usual causes are antivirus quarantine (often `steam_api.dll`; Windows Defender lists what it took in its event log, event 1117) and a runtime that isn't installed (OpenAL, Games for Windows Live's `xlive.dll`): put the file back or install the runtime. PCLauncher starts the `Application` by its file name inside `WorkingFolder`, so a `WorkingFolder` that doesn't hold the program stops the module with “Failed attempt to launch program or document” while RocketLauncher keeps waiting: point it at the program's folder or remove it. The check can't see DLLs a program loads later by itself (a Unity game's plugins are a warning). Reading the programs lets your antivirus scan them, as starting them would, so it may quarantine a file it flags during the check. |
| PCLauncher: a PC game starts its engine (a Doom source port, DOSBox, ScummVM) without the game, or holding Esc to exit does nothing | PCLauncher starts `Application` with the game's `Parameters`, and an engine started without the game's arguments opens its own launcher, picker or prompt. Set them per game with `spindoctor pc-set <System> "<game>" --set "Parameters=…"`, or for a whole wheel with `--from-csv` ([one engine, many games](workflows.md#managing-pc-games)). On exit PCLauncher uses the game's `ExitMethod`. With none, an unknown one, `WinClose Application` without `FadeTitle` or an `AppWaitExe` method without `AppWaitExe`, it closes the program's first window, which some engines ignore or answer with a quit question: `--set "ExitMethod=Process Close Application"` ends the program instead, and `InGame` leaves quitting to the game. `pc-set` refuses keys and `ExitMethod` values PCLauncher doesn't know and warns about a method missing its other key. |
| No game on a wheel starts, and Windows says “System Error … MSVCR100.dll (or another DLL) was not found” for the emulator | `doctor`'s **Emulator programs** check reads each wheel's emulator program (`Emu_Path`, also those a `Games.ini` `Emulator=` picks) and lists the DLLs it needs that aren't there, with the runtime that installs them: a Visual C++ Redistributable by year (x86 for a 32-bit emulator, x64 for a 64-bit one), the DirectX End-User Runtime (June 2010) for `d3dx9_*` / `xinput1_3`, or OpenAL. Newer Visual C++ runtimes don't replace older ones: [restore cabinet dependencies](windows-10-migration.md#restore-cabinet-dependencies). DLLs an emulator loads later (RetroArch's cores, plugins) aren't read; the **RetroArch cores and hotkeys** check finds cores that aren't there. |
| PCLauncher: a PC game starts, but not with the program, settings or controls you set up for it (another copy of the program starts) | PCLauncher starts the `Application` by its file name inside `WorkingFolder`, so when that folder holds its own file of that name (a game that ships its own copy of its engine or emulator), that copy starts, not the one `Application` names. `doctor`'s **PC game programs** check warns about it (**Other copy in start folder**) and names both. Set `WorkingFolder` to the `Application`'s folder, or remove the line so the program starts in its own folder; if the game's own copy is the one to start, point `Application` at it instead. |
| An old PC game (about 2000–2006) stays in a small window, stops with “could not SetDisplayMode with error '16385'”, or hangs before its window opens | It asks Windows 10 for a 16-bit color mode. Give its program Windows' `DWM8And16BitMitigation` (or `16BITCOLOR`) compatibility layer, not a Windows XP mode: [old games](pc-games.md#old-games-windows-compatibility-settings). |
| The exit key doesn't close a PC game, it stays over the frontend, and ending it says “Access is denied” | It runs with administrator rights, which a Windows XP compatibility mode (`WINXPSP3`) can give it without asking, and RocketLauncher, which runs without them, can't close it: [don't use the Windows XP modes](pc-games.md#dont-use-the-windows-xp-modes). |
| A vertical PC or Type X game shows on its side, or the screen stays turned after a game | PCLauncher can turn the screen with RocketLauncher's `Display.exe` before the game and back after it; `Display_0.bat` beside it turns it back by hand: [vertical games](pc-games.md#vertical-games-turning-the-screen). |
| A Doom source port forgets settings changed in its menus, or UZDoom loses the pads' stick binds in some game types (Heretic, Hexen) at every start | `Process Close Application` ends the engine before it saves its settings, and UZDoom 5 needs a `[<Game>.LastRun]` section per game type: [Doom source ports](pc-games.md#doom-source-ports-settings-lost-to-a-forced-close). |
| An N64 PC port shows its “Select ROM” screen at every start, or opens in a window | Pick a `.z64` ROM once from the desktop, as the cabinet's Windows user, and turn on full screen in the port's own settings: [N64 ports](pc-games.md#n64-recompilations-and-ports). |
| AHK cannot launch a program | Inspect effective User Functions for stale helper paths and working directories. |
| DOSBox (eXoDOS module): a game stops with a CheckFile error naming `…\!dos\<folder>\dosbox.conf` | The module starts each game with its own config: `<Config_Folder>\<folder>\dosbox.conf`, by default the `!dos` folder beside the games (`!win3x` for a Windows system). `<folder>` is the game's name, or its short name under `[mapping]` in `Modules\DOSBox\ZipMapping\<System>.ini`. Add the config, or map the game to the folder its config is in. `doctor`'s "DOSBox game configs" check lists every game without one. |
| DOS games lose their saves | They save inside their own folder, which RocketLauncher unpacks from the archive at each start. With `7z_Delete_Temp=true` it deletes that folder when the game closes; `7z_Games_to_Keep` (read only from `Settings\RocketLauncher.ini`, for every system) keeps only that many of the newest unpacked games, whatever `7z_Delete_Temp` says ([unpacked games](xbox.md#unpacked-games)). To keep every DOS game: `7z_Delete_Temp=false` and the wheel's own `7z_Extract_Path` in its `RocketLauncher.ini`, and, with `7z_Games_to_Keep` set, `sevenZGamesToKeep := ""` above `StartModule()` in the DOSBox module, so it also covers RocketLauncher's own clean-up on an error ([games kept unpacked](xbox.md#games-kept-unpacked)). `doctor` notes it under "DOSBox game configs". |
| A disc game (CD, DVD, UMD) waits 10–60 s on the loading screen at every start, the first time and every time after | With `7z_Enabled=true` RocketLauncher tries the archive extensions (`7z_Extensions`) in front of `Rom_Extension` and, when the module calls `7z()`, unpacks the game into `7z_Extract_Path` before the emulator starts; a module that also calls `7zCleanUp()` deletes it again when the game closes (`7z_Delete_Temp=true`, or all but the newest `7z_Games_to_Keep`). 7-Zip writes about 60 MB/s to a hard disk, so a 2.5 GB PlayStation 2 zip waited 53 s, and 2 s once its `.iso` sat beside it. `doctor`'s **Games unpacked at start** check lists such games per wheel and emulator, with the fix for that emulator. For a CD game an emulator reads as `.chd` (PCSX2, DuckStation, Flycast, MAME, most RetroArch disc cores), `chdman createcd -i "<game>.cue" -o "<game>.chd"` (or the `.gdi`), then `chdman verify` and an `extractcd` round trip; a DVD image stays `.iso` (older chdman has no `createdvd`). chdman can't read a CloneCD `.ccd`: a CloneCD set (`.ccd`, `.img`, `.sub`) becomes a `.chd` only through a `.cue` beside it, and that `.chd` leaves out the `.sub` subchannel data, which an emulator started on the `.ccd` reads; unpack a set with no `.cue` beside the archive. Else unpack the image, or the sheet and its tracks, beside the archive, and check each file's CRC32 against `7z l -slt`. Add the new extension to `Rom_Extension`, then move the archive out of `Rom_Path`: while it's there it still comes first. Game folders (DOSBox, MUGEN, OpenBOR, Xbox) stay unpacked instead, as for DOS games above; RocketLauncher reuses a folder only while its size matches the archive's, so a build that rewrites its own log smaller is unpacked again unless the module starts the kept folder itself. An archive beside a file of the same game that RocketLauncher starts first (a `.zip` beside the `.gz`) is never used: the check lists those too. |
| A wheel's kept unpacked games (DOS, MUGEN, OpenBOR, Xbox, 3DS) are deleted, all but the newest, though its module doesn't call `7zCleanUp()` | RocketLauncher's shared code calls it too, on an error that ends a start and when the fade's interrupt key (`Fade_Interrupt_Key`) stops an unpack, and with `7z_Games_to_Keep` set it deletes every folder in the wheel's `7z_Extract_Path` but the newest. Set `sevenZGamesToKeep := ""` above `StartModule()` in the module and `7z_Delete_Temp=false` in the wheel's `RocketLauncher.ini`: [games kept unpacked](xbox.md#games-kept-unpacked). |
| A game kept unpacked starts the first time, then stops with the module's “Could not find …”, the game's name missing from the path | On a wheel with `Skipchecks=Rom Extension`, RocketLauncher blanks the game's name when it reuses an unpacked folder. Start kept games straight from their folder: [a kept game loses its name](xbox.md#a-kept-game-loses-its-name). |
| A game's saves seem gone after its archive was unpacked for good or made into a `.chd` | RocketLauncher starts `<game name>.<ext>`, so a file named otherwise inside the archive (`… (En,Fr)_apfix.nds`, or a disc's `.cue` made into `<game>.chd`) takes the game's name when it leaves the archive. Emulators that name saves and save states after the game's file (melonDS's `.sav`, RetroArch's `.srm`) look for the new name: rename the old files to match, with the emulator closed. Emulators that save by the disc's own ID (Flycast's VMUs, PPSSPP) aren't affected. |
| A game on a mixed wheel starts with the wrong keys or settings | Read the system name and key profile in `RocketLauncher.log`: [combined wheels](combined-wheels.md#check-it). |
| A game starts on the wheel's default emulator, not the one its `Games.ini` section names | RocketLauncher reads `[<game>]` in `Settings\<System>\Games.ini` only under the game's database name exactly as written (case aside). A section under a short, old or other-region name, or with one space fewer (`[Fairyland Story]` for `Fairyland Story, The (1991)(SPS)(Craig)`), does nothing and shows no error, so the game starts on `Default_Emulator`. Rename the section to the database name. `doctor`'s **Games.ini sections** check names such sections and the game each is probably for, a game whose `System=` names a system with no RocketLauncher settings (it doesn't start), and an `Emulator=` that no `Emulators.ini` defines on a wheel with `Skipchecks` (elsewhere **ROM paths** reports it). Sections for games no longer on the wheel are listed as a harmless tidy-up. |
| A Genre menu entry shows the whole wheel | A genre with the wheel's own name is the wheel's own list: [Genre lists](combined-wheels.md#genre-lists). |
| Double menu movement after certain games | A second mapper probably survived launch. Inspect User Functions and RL keymapper settings, not just Windows startup. |
| RocketLauncher's Pause menu lists a game's discs under Change Disc, but picking one does nothing, with no error | Pause offers Change Disc for a game whose name has `(Disc`, `(Disk` or `(Side` (also `(Cart`, `(Tape`, `(Cassette`, `(Part`), with those capitals, when two or more files named like it up to that word, with the extension of the file it starts, are in its `Rom_Path`. Picking a disc runs the module's `MultiGame:` step, and RocketLauncher adds an empty one to a module that has none, such as Hatari's and SimCoupe's: on a real cabinet picking Disk 2 of an Atari ST game closed the menu and changed nothing. Set `ChangeDisc_Menu_Enabled=false` under `[General Options]` in `Settings\<System>\Pause.ini` (`use_global` takes the value in `Global Pause.ini`), or use a module whose `MultiGame:` step changes the disc. `doctor`'s **Pause menu** check lists such wheels. |
| RocketLauncher's Pause menu Load State saves over the slot instead of loading it | Pause sends the emulator's `Pause_Load_State_Keys`, one entry per slot separated by `\|`, from its section in `Settings\<System>\Emulators.ini`, else `Global Emulators.ini`; when they are its `Pause_Save_State_Keys`, Load State saves. Set them to the keys the emulator loads with: Kat5200 saves on Shift+1–9 and loads on Alt+1–9, so `Pause_Load_State_Keys=!{1}\|!{2}\|…\|!{9}`. `doctor`'s **Pause menu** check finds a load slot that sends a save slot's keys. |
| Refresh stopped after upgrade | Regenerate helpers/tasks with the current EXE path and same tool selections; run `doctor`. |
| Toolkit “exe/FadeTitle/SteamID” error | Reinstall the helper using `install-tools`; module routing and placeholders must agree. |
| Synthetic wheel missing INI/stuck fade | Rebuild with the current version; do not substitute ordinary PC-game INIs for recursive launch routing. |
| Newly added wheel won't open | Check HyperSpin `Settings/<System>.ini` as well as database/media and RL settings. |
| After `add-system --output-dir` (or `add-pc-system --output-dir`) the live HyperSpin folder has the new wheel's `Settings\<System>.ini` and theme, or the staged `Main Menu.xml` lists only the new wheel | Older versions staged only some files. Don't copy a staging folder they made over the live folders: its `Main Menu.xml` drops every other wheel, and its `Settings\<System>.ini` is RocketLauncher's, with `Rom_Path` naming the staging folder. A current release stages every file: HyperSpin's in the folder itself, RocketLauncher's in its `RocketLauncher` subfolder. |
| Vectrex games show white vectors, no color overlay (or another game's) | MESS reads overlays only from `artwork\vectrex\vectrex.lay`, not old `.art` files, and RocketLauncher's MESS module asks for a game's view only when `artwork\Vectrex\<game>.png` is there. Each game needs a view named exactly as its ROM, above any longer name it starts with. `doctor` (Vectrex overlays) says what's missing: [Vectrex overlays](vectrex-overlays.md). |
| “Cannot find” `\Databases\<System>\<System>.xml` | RocketLauncher wants that game list even for a system that isn't on the Main Menu: [an empty one is enough](pinball.md#rocketlauncher-says-it-cant-find-the-systems-database). |
| Visual Pinball X won't start, or ignores its settings file | The stock module is for versions 8 and 9, and 10.8.0 reads an INI beside the program only with `-Ini`: [Visual Pinball X](pinball.md#visual-pinball-x). |
| Panel buttons move BAM's camera or open its menu in Future Pinball | Its default keys are letters: [change them in `bam.cfg`](pinball.md#future-pinball-with-bam). |
| Some Future Pinball tables crash as they start, while others play | Model Render Quality is Medium (the default) or Low, which draws parts' low-detail models, and some tables carry a broken one: [set it to High](pinball.md#future-pinballs-own-settings). |
| Future Pinball's view zooms in and follows the ball, or the table looks stretched | Camera Follows the Ball is on, and the resolution is 1024×768, when they aren't set: [Future Pinball's own settings](pinball.md#future-pinballs-own-settings). |
| RocketLauncher stops Pinball Arcade with “Cannot find” `…\settings.dat` | The module checks for the DirectX 9 program's settings file: [skip that check for DirectX 11](pinball.md#pinball-arcade). |
| Pinball Arcade switches the screen to another resolution, with black bars | Its DirectX 11 full-screen mode changes the display mode, whatever its settings say: [run it in a borderless window](pinball.md#full-screen-changes-the-screens-resolution). |
| Pinball Arcade forgets its camera view, or the keys set in its Controls menu | It saves its settings only when a game ends, and didn't keep new keys: [Pinball Arcade](pinball.md#pinball-arcade). |
| A 3DS game stops at a message that it is encrypted | Azahar runs decrypted `.3ds` / `.cci` dumps only, and `.cia` files must be installed: [3DS games](nintendo-3ds.md#games). |
| DS saves are gone after moving from DeSmuME to melonDS | DeSmuME's `.dsv` adds a footer, and melonDS reads `<name>.sav` from its own save folder: [convert them](nintendo-ds.md#saves-from-desmume). |
| PS2 games on PCSX2 2.x come up small in the middle of the bezel, or RocketLauncher's PCSX2 module waits and errors | The stock module is for PCSX2 1.x, and 2.x's main window is there from the start, only hidden: [wait for the game's window](playstation-2.md#starting-games-from-rocketlauncher). A `.gz` game's first start also builds its index before the window appears. |
| Atari Jaguar games on BigPEmu open in a small window, or full screen over the bezel | RocketLauncher has no BigPEmu module, and BigPEmu applies a display mode set with `-setcfgprop` only after its window opens: [give the window its place and size](atari-jaguar.md#starting-games-from-rocketlauncher) on the command line. |
| A game plays in a small window in the middle of the screen, with a small bezel around it (ZiNc games, for one) | With a bezel image, RocketLauncher keeps the emulator in a window, and a module that starts its bezel in `fixResMode` doesn't resize that window: it stays at the emulator's own size, centered, and the bezel is shrunk to fit around it. ZiNc's renderer draws only 640x480. `doctor`'s **Bezel window size** check names the wheels and games. Turn the bezel off (`Bezel_Enabled=false` under `[Bezel]` in `Settings\<System>\RocketLauncher.ini`, or in the game's section of `Game Options.ini`): the ZiNc module then sets `FullScreen = 1` in ZiNc's `renderer.cfg` itself. Or start the games with an emulator RocketLauncher sizes to the bezel (MAME, for the ZiNc games). For another `fixResMode` emulator, set its own window size to the bezel's screen area, the corners in the `.ini` beside the bezel image. |
| A game shows small in a corner of the screen, in its bezel (often after adding 4K bezel pictures) | RocketLauncher places the game by the `.ini` beside the bezel picture, named like it (`Bezel.png`, `Bezel.ini`). Without one it logs “Bezel Ini file not found” and takes the screen's width and height from the picture's top-left corner, so a picture bigger than the screen has the game in its top-left part. Add the `.ini` that came with the picture, or measure the screen area in it: [where the game sits](cabinet-architecture-reference.md#pause-menu-bezels-and-cursors). |
| `bezelEnabled := "true"` or `BezelStart()` in a module shows no bezel, or only one emulator on a wheel should have one | RocketLauncher decides when it builds the game's script, before the module runs: with `Bezel_Enabled=false` it leaves its bezel code out and puts empty functions in its place. Turn bezels on for the wheel (`[Bezel]` in its `RocketLauncher.ini`) or per game (`Bezel_Enabled=true` in the game's section of `Settings\<System>\Game Options.ini`); there is no per-emulator setting. A module can show the picture in a window of its own instead: [bezels](cabinet-architecture-reference.md#pause-menu-bezels-and-cursors). |
| A Naomi game on Flycast stops with "Cannot open" a ROM, BIOS or `.chd`, though it ran on Demul | Flycast knows sets by their name in a recent MAME and checks every file: sets dumped for older Demul builds, and GD-ROM discs not in a folder named after the set, don't load: [Naomi and Atomiswave sets](sega-dreamcast-naomi.md#naomi-and-atomiswave-sets). |
| A Naomi 2 game on Demul 0.7a shows nothing, or Demul stops at a "Load File" box ("Unable to find 'epr-21578h.ic27' in romset 'naomi'") | Demul 0.7a quits on `-run=naomi2`, and it wants MAME's BIOS zips, not the older Demul-style ones: [Demul 0.7a](sega-dreamcast-naomi.md#demul-07a). |
| Naomi and Atomiswave games on Demul 0.5.7 play in a small window at the top left | Its RocketLauncher module writes a blank window size, which the gpuDXv3 plugin uses: [use gpuDX11](sega-dreamcast-naomi.md#the-small-window-in-demul-057). |
| Model 3 games on a Supermodel 0.4 build don't start from RocketLauncher ("error waiting for the window "Supermodel ahk_class SDL_app" to become active", or `RLDLL.hideWindowTitleBar`) | The SuperModel module didn't get 0.4's window, cause unknown; stay on r458: [Supermodel 0.4](cabinet-architecture-reference.md#supermodel-04-builds). On r458 the same error comes now and then, and a second start passes. |
| Every Namco System 11 game in ZiNc (Tekken, Soul Edge) crashes as it starts | ZiNc's System 11 player loads `c:\pr1data.8k` from the root of drive C: [ZiNc](cabinet-architecture-reference.md#zinc-namco-system-11-games). |
| A Daphne game won't start though its ROM and video seem to be there | `.m2v.bf` and `.ogg.bf` files (a `vldp_dl` folder) aren't video; the framefile needs plain `.m2v` and `.ogg` files: [Daphne video files](cabinet-architecture-reference.md#daphne-video-files-and-hypseus-singe). |
| A MAME game starts on one wheel but not on another wheel with its own ROM folder | The MAME module gives MAME only the wheel's `Rom_Path` (and `MAME_BIOS_Path`), and the game's parent, BIOS or device zip isn't there: [a MAME wheel with its own ROM folder](cabinet-architecture-reference.md#a-mame-wheel-with-its-own-rom-folder). |
| A casino or poker game stops at an operator setup screen or a memory error at every start | It has to be set up once, and MAME keeps the result in `nvram\<set>`: [first start](cabinet-architecture-reference.md#a-mame-wheel-with-its-own-settings). |
| 3DS games on Azahar have no Miis to pick from | A new install's Mii list, `CFL_DB.dat`, is empty: [fill it from shared Mii QR codes](nintendo-3ds.md#an-empty-mii-list). |
| Miis in a 3DS game (Miitopia) have a red "no entry" sign for a head, and Azahar's log says "Mii data file missing" | The console's Mii face data, system title `0004009B00010202`, isn't installed, and an old Citra `00000000.app.romfs` dump alone is ignored: [Mii face data](nintendo-3ds.md#mii-heads-show-a-red-no-entry-sign). |
| A PlayStation Vita game from a No-Intro `.psv` won't install in Vita3K | The image is the raw cartridge without the cartridge key, so its license can't be opened: [add the game's NoNpDrm license](playstation-vita.md#no-intro-cartridge-images-psv). |
| Vita games show "N pipelines compiled" in a corner, or a first start stops at a setup or welcome window | Vita3K's defaults: [the settings a cabinet wants](playstation-vita.md#settings). |
| A Vita game quits by itself a few seconds after it starts, stays black or on "Please wait", or stops at a PSN notice | Some games need Vita3K's pretend PSN sign-in (`psn-signed-in`) on and a few need it off, and Vita3K has no switch for it: [set it per game](playstation-vita.md#psn-sign-in-per-game). If `vita3k.log` shows the game opening `addcont0:/...` just before it quits, an add-on without its license stops it: [add-ons](playstation-vita.md#add-ons-dlc). A game still black or crashing may need its [official update](playstation-vita.md#official-updates). |
| Vita3K's log says "NoNpDrm installation failed, deleting data!" | The dump lacks some of the game's files: a dump made for rePatch keeps them, decrypted, in `patch\<title ID>`, and Vita3K can't install it. Use another dump: [dumps Vita3K won't install](playstation-vita.md#dumps-vita3k-wont-install). |
| A DSiWare game sits on a white screen in melonDS | melonDS runs DSiWare only once it is installed into the NAND; the melonDS DS core does that per game: [why the core](nintendo-dsi.md#why-the-core-not-melonds). |
| A RetroArch game stops at start with "Your LibRetro_… dll is set to <core> but could not locate this file" | RocketLauncher's RetroArch module gives each game the core named by `LibRetro_Core`: under the game's `[<game>]` section, then the wheel's `[<System>]`, of `Modules\RetroArch\<System>.ini`, then `RetroArch.ini`, else the module's own default for the system. It loads that core from the `cores` folder beside `Emu_Path`, and stops when it isn't there, often after moving to a RetroArch that came with other cores. `doctor`'s **RetroArch cores and hotkeys** check names each wheel and core, the games it stops and the closest installed core: set `LibRetro_Core` to that core, or put the missing `.dll` in `cores`. |
| RetroArch says "Could not read content file" for a DSiWare zip, or RocketLauncher finds no game in it | The zip holds a file named `00000000` (or similar) with no extension: [rename it inside the zip](nintendo-dsi.md#game-files). |
| A RetroArch game plays behind the frontend, then RocketLauncher stops with "error waiting for the window RetroArch ahk_class RetroArch to become active" | The stock RetroArch module waits for the window to come forward but never brings it forward: [bring it forward](nintendo-dsi.md#starting-games-from-rocketlauncher). |
| A PC Engine CD, TurboGrafx-CD or PC-FX game in `.chd` doesn't start, and RocketLauncher says "RetroArch only supports … games in ccd or cue format" | The cores read `.chd`, but RocketLauncher's RetroArch module accepts only `.ccd` and `.cue` for these systems: [let it pass `.chd`](cabinet-architecture-reference.md#rocketlaunchers-retroarch-module). |
| TurboGrafx-CD games start on a Japanese System Card screen, and Coin opens a Japanese menu | Beetle PCE Fast uses the Japanese System Card 3.0 unless its options name the US card: [a US card for one wheel](cabinet-architecture-reference.md#options-for-one-wheel-or-one-game). |
| One RetroArch game doesn't start while the rest of its wheel does, and RetroArch's log says "Failed to load content" | The core may not take that game (an old Nestopia core and Konami's VRC mapper games, for one): [another core for that game](cabinet-architecture-reference.md#rocketlaunchers-retroarch-module). |
| An N-Gage game stops at start with "System error" in EKA2L1 | The card dump lacks N-Gage libraries other games install to the phone: [missing system libraries](nokia-ngage.md#missing-system-libraries). |
| An N-Gage game says "Unable to create save game space", or quits right after it starts | EKA2L1 mounts a card read-only unless told otherwise, and the game writes to its card: [writable cards](nokia-ngage.md#game-files-memory-cards). |
| EKA2L1 shows "New update available" over a game, or leaves a console window on screen | Its update check at start, and the console it opens for command-line options: [starting games](nokia-ngage.md#starting-games-from-rocketlauncher). |
| The N-Gage 2.0 app in EKA2L1 says "There was an error validating your certificate", or calls every game "File is corrupted" | Its certificate ran out in 2009, and EKA2L1 can't open the games' protected content: install each game's own package and start it with `--run` ([N-Gage 2.0 games](nokia-ngage.md#n-gage-20-games)). |
| An N-Gage 2.0 game started with `--run` shows EKA2L1's phone menu instead ("imported DLL ArenaEnv.dll not found" in `EKA2L1.log`) | The games load the N-Gage app's libraries: keep the app installed on the phone ([N-Gage 2.0 games](nokia-ngage.md#n-gage-20-games)). |
| A Nintendo 64DD disk (`.ndd`) never starts from RocketLauncher, and Project64 opens a file box asking for the 64DD IPL | RocketLauncher's Project64 module notes say original disks aren't supported, but LuigiBlood's 64DD build of Project64 2.4 runs them once `Config\Project64.cfg` names the 64DD BIOS under `[default]` (`Disk IPL ROM Path=`), and `ndd` is in `Rom_Extension`: [64DD disks](nintendo-64dd.md#the-64dd-bios-ipl). |
| A 64DD disk game's saves are gone at its next start | Project64 saves into `<disk name>.ndr` beside the disk; a zipped disk is unpacked into RocketLauncher's temp folder, and the save is deleted with it: [keep disks unzipped](nintendo-64dd.md#keep-disks-unzipped). |
| RetroArch's mupen64plus_next says "failed to load ROM" for a 64DD disk (`.ndd`) | The core can't start a disk alone: its "N64 Disk Drive" subsystem wants a cartridge too. Use Project64's 64DD build: [64DD disks](nintendo-64dd.md#retroarch-cant-start-a-disk-alone). |
| 64DD disk games in Project64 show dotted lines over shapes and jagged edges, while cartridge conversions look right | GLideN64 takes per-game settings by the game's name, and every disk starts from the 64DD IPL, so a `[64DD%20IPL%20(JPN)]` section in `Plugin\GFX\GLideN64.custom.ini` reaches every disk game: [remove it](nintendo-64dd.md#gliden64-sees-every-disk-as-the-ipl). |
| Pokemon Mini games look stretched, wider than the real screen | PokeMini's own full screen stretches the picture to the screen's shape, and `fullscreen=yes` in `pokemini_win32.cfg` wins over the command line: [run it in a window sized to the picture](cabinet-architecture-reference.md#pokemini-full-screen). |
| A PSP game on PPSSPP says the memory card is full, or that there is no room to save | Some games can't handle the free space of PPSSPP's default 16 GB memory stick: set [`MemStickSize = 1`](cabinet-architecture-reference.md#ppsspp-per-game-files-and-the-memory-stick) in `ppsspp.ini`. |
| Disc games (Saturn, Neo Geo CD, PC-FX, …) start without their own disc, and DAEMON Tools says “Close all running applications which may use your virtual drive” | An emulator was closed by force while it read the mounted disc, and DAEMON Tools Lite now refuses every mount and unmount, though no program shows a handle on the drive. Restart its “Disc Soft Lite Bus Service” as administrator. That frees the disc but also removes the virtual drive, so add it back (`DTCommandLine.exe --add --type "dt"`) and check its letter (`--get_letter --type "dt" --number 0`): RocketLauncher mounts on SCSI drive 0, else DT drive 0. Close emulators with the exit key, not by ending the process, while a disc is mounted. |
| RocketLauncher's Pause menu offers Change Disc and lists the discs, but picking one does nothing, with no error | The wheel's module has no disc step (`MultiGame:`), as the Hatari, SimCoupe and DuckStation modules: set `ChangeDisc_Menu_Enabled=false` under `[General Options]` in `Settings\<System>\Pause.ini`, and change discs the emulator's own way: [modules without a disc step](multi-disc-games.md#modules-without-a-disc-step). |
| After Change Disc a Sega CD game on RetroArch stays on Disc 1 with the tray open or shows "CLOSE THE CD DOOR", or SSF (Saturn) closes while it loads the next disc | A running Sega CD game shuts the tray again before the stock module's disc key arrives, PicoDrive moves its tray only at a game's own disc prompt, and RocketLauncher puts SSF back to full screen before the disc step: [Sega CD](multi-disc-games.md#sega-cd-on-retroarch), [Sega CD 32X games](multi-disc-games.md#sega-cd-games-that-need-the-32x), [Saturn](multi-disc-games.md#sega-saturn-on-ssf). |
| A PlayStation game started from a playlist in DuckStation jumps to disc 2 while it boots | DuckStation's automatic disc change moves on whenever a game stops the drive, which some games do while booting. Turn it off for that game, one `gamesettings\<serial>.ini` per disc: [DuckStation](multi-disc-games.md#playstation-on-duckstation). |
| The screen freezes when a game starts, and only turning the PC off gets out of it | RocketLauncher waits for the game's script with no time limit, so an AutoHotkey or Windows error box behind the frontend can leave it waiting: [the cabinet freezes when a game starts](#the-cabinet-freezes-when-a-game-starts-rocketlauncher). |
| A game doesn't start: the frontend comes straight back with nothing on screen, and `RocketLauncher.log` says “Possible duplicate launch or emulator never closed from previous launch” | RocketLauncher won't start a game while a program with the file name in the emulator's `Emu_Path` is running, from any folder: an emulator an earlier game left running (it crashed, a box kept it open, or its window was hidden), or a copy started for other work. The log line names the program and its process ID. End that process, then find out why the earlier game's emulator didn't close; give a copy kept for other work its own file name. `spindoctor test` reports it as “Game didn't start: RocketLauncher closed after N seconds”: [one copy at a time](cabinet-architecture-reference.md#starting-and-closing-games). |
| The exit key also sets off the emulator's own action for that key (a menu, leaving full screen, a pause screen), or a game that uses Esc itself closes | RocketLauncher adds `~` to every key in `Exit_Emulator_Key` (under `[Exit]`), with or without one in the setting, so the emulator gets the key too; `Force_Hold_Key` and `Exit_Emulator_Key_Wait` aren't read by RocketLauncher 1.2. An action that only shows as the game closes is harmless. Clear the emulator's key when its action gets in the way of the close, such as PCSX2's [pause menu on Escape](playstation-2.md#settings). For games that use Esc, make the exit a hold: `Exit_Emulator_Key=H2000:Esc` in the wheel's `RocketLauncher.ini` closes them once Esc is held for 2 s, and a tap reaches the game: [the exit key](cabinet-architecture-reference.md#starting-and-closing-games). |
| Settings changed in a game's or emulator's own menus are gone at its next start | It was closed by force: PCLauncher's `ExitMethod=Process Close Application` (or `Process Close AppWaitExe`), or a module's `Process Close`, ends the program at once, and most programs write their settings as they quit. Set them in the program's settings file while it is closed, and use `Process Close` only for a program that ignores a window close: [closing by force](cabinet-architecture-reference.md#starting-and-closing-games). |
| Every Flash game on EZ Flasher waits about 43 s on the loading screen, then goes back to the wheel with no message | EZ Flasher has no Flash player of its own: it shows games in Adobe's Flash ActiveX control, which Windows' Flash removal update takes out, so it quits at once and RocketLauncher waits for its window. `doctor`'s **EZ Flasher** check warns: [play them with Flash Player Projector](#flash-games-wait-then-go-back-to-the-wheel). |
| AppleWin shows its "About AppleWin" box at every start, and the exit key doesn't close the game | The registry value `Configuration\Version` doesn't name the running AppleWin's version: [set it after every update](computer-wheels.md#the-about-box-at-every-start). The stock module also needs changes for AppleWin 1.32 (disk change, disk swap, 800K disks, Pause menu keys): [the stock module](computer-wheels.md#the-stock-module-and-applewin-132). |
| A computer game stops at a prompt or an error instead of starting (`]`, `READY.`, "101 no AUTO* file", "NOT YET IMPLEMENTED in line …") | Nobody types at a panel, so the game has to start by itself: a module command for an Apple II binary file ([`BRUN`](computer-wheels.md#games-that-stop-at-the-basic-prompt)), a loader named `AUTO…` on a SAM Coupe disk ([101 no AUTO* file](computer-wheels.md#disks-that-stop-on-101-no-auto-file)), true drive emulation with VICE's device traps off for a Commodore 64 disk with its own fast loader ([fast loaders](computer-wheels.md#disks-with-their-own-fast-loader)), the Lynx 96K for a 96K tape ([the 96K model](computer-wheels.md#the-96k-model)). A MAME/MESS script that presses Reset runs again after every reset: [guard it](computer-wheels.md#mess-and-mame-a-script-at-start). |
| Sharp X68000 games on XM6 TypeG open in a small window or with the status bar, ignore the panel, or stop where they next read their disk | XM6 save states bring their own settings and keep only their disks' paths, and the panel needs JoyKey Mode turned on after each load: [XM6 TypeG](computer-wheels.md#sharp-x68000-on-xm6-typeg). |

### The cabinet freezes when a game starts (RocketLauncher)

RocketLauncher 1.2 builds one AutoHotkey script for each launch: its own settings,
the module, its library files, the User Functions files and, last, the game's
key-remap profile from `Profiles\AHK`, added word for word. The profile is the first
of `<System>\<game>.ahk`, `<System>\<emulator>.ahk`, `<System>.ahk` and
`_Default.ahk` that exists. RocketLauncher runs the script in its own `AutoHotkey.dll`
(AutoHotkey_H 1.1.13) with `ahktextdll`, then waits for it with no time limit, so
whatever stops the script stops the cabinet. Before turning the PC off, press Alt+Tab:
it can show a box hidden behind the frontend. Then check these:

- **An AutoHotkey load error.** One bad line anywhere in the built script, such as
  the same hotkey twice in a profile (“Duplicate hotkey”) or a line this old
  AutoHotkey doesn't know, makes it refuse the whole script with an “AutoHotkey.dll”
  error box. `ahktextdll` doesn't return until that box is closed, and the box opens
  behind the frontend, so the cabinet looks frozen. A fault in a module hangs every
  game that uses it; one in a profile, the games that load that profile. `doctor`'s
  **Keymapper profiles** check finds a profile that defines a hotkey twice, and its
  **Keymapper hotkeys** check reads the same profiles for hotkeys that RocketLauncher's
  menu keys switch off.
- **An AutoHotkey runtime error.** An error while the script runs (its box ends
  “The current thread will exit”) stops the module, but the script stays loaded for
  its hotkeys and timers, so RocketLauncher keeps waiting. This box opens behind the
  frontend too. One of these is “Failed attempt to launch program or document” from
  PCLauncher: RocketLauncher's `Process.Run()` starts the program by its bare file
  name inside the start folder, without `UseErrorLevel`, so a `WorkingFolder` that
  doesn't hold the program fails this way. Set `WorkingFolder` to the program's own
  folder, or leave it out to get that folder.
- **A game that can't start.** A program that needs a DLL that isn't there ends at
  once with exit code `0xC0000135`, and Windows shows “System Error … was not found”,
  also when RocketLauncher started it. On a cabinet that box can sit behind the
  frontend. Windows logs each such box in the System log as event 26 from
  “Application Popup”. When a module gives up waiting for a program's window, it
  shows RocketLauncher's own full-screen error screen (`ScriptError` in
  `Lib\Shared.ahk`), which ends by calling `ExitModule()`. RocketLauncher's own
  comment there warns that this has a small chance of looping back into
  `ScriptError`; that is read from the code, not seen on a cabinet. To find the
  missing file, start the game's program from Windows once, or list the boxes
  Windows logged:

  ```powershell
  Get-WinEvent -LogName System -FilterXPath "*[System[Provider[@Name='Application Popup'] and (EventID=26)]]" -MaxEvents 20 |
      Format-List TimeCreated, Message
  ```

- **Antivirus took a game file.** Antivirus programs often quarantine `steam_api.dll`,
  `steam_api64.dll` and similar files from game folders, and the game then can't
  start (above). It happens when anything reads the file, not only when the game
  starts: a scan of the games drive (on a real cabinet one took 15 files at once), a
  copy, a hash, a backup or `doctor`'s program checks, so a game that ran yesterday can
  fail today. Moving a game folder within its drive is a rename and reads no file.
  Defender's own list (`Get-MpThreatDetection`) can have dropped detections that its
  event log still holds: events 1116 (found) and 1117 (action taken) in
  `Microsoft-Windows-Windows Defender/Operational`, with the file after “Path:”. This
  lists the files it quarantined:

  ```powershell
  Get-WinEvent -LogName 'Microsoft-Windows-Windows Defender/Operational' -FilterXPath '*[System[(EventID=1117)]]' |
      Where-Object { $_.Message -match 'Action: Quarantine' } |
      ForEach-Object { '{0:yyyy-MM-dd HH:mm}  {1}' -f $_.TimeCreated, [regex]::Match($_.Message, 'Path:\s*(.+)').Groups[1].Value.Trim() }
  ```

  Restore (from Windows Security's Protection history) or replace only files you
  trust: some are named as trojans, not only as cracks. Allow a file you trust on its
  own; don't exclude a whole games folder.
- **Finding where it stopped.** Below `Logging_Level=10` (under `[Logging]` in
  `Settings\RocketLauncher.ini`), RocketLauncher keeps its log lines in memory and
  writes them to `RocketLauncher.log` only at a few points. One is just before the
  module starts, so after a forced power-off the log can end at “Main - Running
  module”, however far the launch got. At level 10 each line is written as it is
  logged. Set it back afterward: a high level slows every launch, and `doctor`'s
  **RocketLauncher settings** check notes level 4 or higher.
- **A box asking which AutoHotkey version to run.** Once AutoHotkey v2 is installed,
  `.ahk` files open through its launcher, which picks v1 or v2 from the script and
  can ask in a box when it can't tell. A box like that over a running game takes its
  keyboard focus. Give scripts that run on their own `#Requires AutoHotkey v1.1` (or
  `v2.0`) as their first line, or start them with the right `AutoHotkey.exe`. Never
  put it in RocketLauncher's modules, profiles or User Functions: AutoHotkey 1.1.13
  is older than `#Requires` (added in 1.1.33) and refuses the line (“This line does
  not contain a recognized action”), which is the first cause above.

### Flash games wait, then go back to the wheel

RocketLauncher's EZ Flasher module starts `flasher.exe` (E-Z Flasher), a small
.NET program with no Flash player of its own: it shows each game in Adobe's Flash
ActiveX control (CLSID `{D27CDB6E-AE6D-11cf-96B8-444553540000}`). Windows' Flash
removal update (KB4577586, in Windows 10's cumulative updates since 2021) takes that
control out, and Windows 11 never had it. `flasher.exe` then quits at once, with no
window and no message, and
the module waits for its "E-Z Flasher" window until RocketLauncher gives up: on a
real cabinet every game went back to the wheel after about 43 s. `doctor`'s
**EZ Flasher** check finds each wheel whose `Default_Emulator`, or a game's
`Games.ini` `Emulator=`, runs the `EZ Flasher.ahk` module while the control isn't
registered.

- **Fix:** play the games with Flash Player Projector, Adobe's standalone player
  (`flashplayer_<version>_sa.exe`), which needs no ActiveX and no install.
  RocketLauncher has a module for it. Give it a section in
  `Settings\Global Emulators.ini`:

  ```ini
  [Flash Player Projector]
  Emu_Path=..\Emulators\Flash Player Projector\flashplayer_17_sa.exe
  Rom_Extension=swf
  Module=Flash Player Projector.ahk
  ```

  Then set `Default_Emulator=Flash Player Projector` in the wheel's
  `Settings\<System>\Emulators.ini`, and change any `Emulator=EZ Flasher` in its
  `Games.ini`. On a real cabinet, Flash Player 17's projector started every game
  that EZ Flasher couldn't, full screen and in the game's own shape (EZ Flasher
  stretched them). Per-game key profiles (`Profiles\AHK\<System>\<game>.ahk`)
  work the same unless they name EZ Flasher's window, but one named after the
  emulator (`<System>\EZ Flasher.ahk`) is loaded only for that emulator: rename it
  after the new one (`Flash Player Projector.ahk`).
- **The player's "Open" box:** the module loads each game by typing its path into
  the projector's own Open box, which is on screen for well under a second.
  `spindoctor test` gives a dialog box `test_popup_grace` seconds (5) before it
  calls it a pop-up, so the game passes, with the box noted in its details ("A
  dialog box went away … (not counted): 'Open'"). With `test_popup_grace 0` these
  games fail.
- **A game that stays on a white screen** in any player may be no game at all: a
  `.swf` of only a few KB is usually a web loader, which fetches the real game from
  its website. It can't play offline, and not at all once the site is gone. On a real
  cabinet the one such file was 7 KB, and the smallest real game on the wheel 29 KB.
  Put the full game's `.swf` on the wheel instead.
- **Putting the ActiveX control back** needs an old Adobe installer from outside
  Adobe (Adobe no longer offers it) and puts an unsupported browser plug-in back
  into Windows. Don't.

## Metadata and scraping

Provider requests/errors are in `.spindoctor/scraper.log` (rotating).
“Failed: 500” can be a failed-item count, not HTTP 500. Inspect per-item errors.
Logs redact passwords, keys, and the ScreenScraper user name in request addresses,
not all identifying data.

- **403/login failure:** use **Setup → Download accounts → Test accounts**, or `config verify-credentials`.
  ScreenScraper account and developer credentials are different; change the
  latter only if you have an issued pair. ScreenScraper refuses the bundled
  `devid=SpinDoctor` on every request ("Erreur de login : Vérifier vos
  identifiants développeur !"), whatever the user login, and `doctor` warns while
  it is set. A developer pair comes from ScreenScraper on request, through its
  [forum](https://www.screenscraper.fr/forumsujets.php?frub=12&numpage=0); the
  member sign-up page gives only the user login. Until you have a pair, Skraper,
  ScreenScraper's own app, gets its media with the member login alone, and
  `media-scan` puts them in: [media from Skraper](media-sources.md#media-from-skraper).
- **Rate limit/closed API/non-JSON response:** inspect the provider message,
  wait or check current account limits. Quotas can change; repeated retries
  will not bypass them.
- **"Stopped looking up games":** the source refused the login or the allowance is used
  up, or three games in a row had no connection, so the rest would have failed too. They
  are listed as not looked up. Fix what the message names, then run again.
- **"ScreenScraper failed for … game(s)" (or TheGamesDB):** the other source's
  answer was used and not cached. The first failure above it says what went wrong.
  Run the command again later to fill in the rest.
- **"no sure match: the closest is …":** the best match was below `match_threshold`,
  so nothing was downloaded. Pick the right one with **Fix one game** on Metadata & Media
  (`match candidates`, then `match set`), pin a `config game-override` ID, or use
  `--auto-best` to take the closest when it is at least 60% alike or ScreenScraper has it
  under the same file name.
- **Wrong match:** pick the right one in the same place, or pin a
  `config game-override` ID, then refetch deliberately. Clearing a cache
  does not undo already-written XML.
- **Region tags:** matching normalizes common variant tags; review ambiguity.
- **TheGamesDB finds nothing for a game it has:** its name search matches the
  title's punctuation (`007: Blood Stone`, not `007 blood stone`). SpinDoctor sends
  the ROM name without its region tags and with ` - ` as `: `, then the title's
  parts, longest first (at most three names, each one request). If it still misses,
  look the game up on thegamesdb.net and pin its ID with `config game-override`.
- **`--source launchbox` finds nothing:** run `spindoctor launchbox-db status`; with no
  index, run `spindoctor launchbox-db update --apply` (about 100 MB, once). A wheel
  whose name isn't a LaunchBox platform needs `config system set "<wheel>"
  --launchbox-platform "<platform>"` (LaunchBox's own spelling). Arcade wheels
  named by MAME set (`pacman`) don't match LaunchBox's titles. See
  [media sources](media-sources.md).
- **LaunchBox gives a mod's or hack's details for the real game** (a 2018 year, an
  unknown maker, "Not Rated"): LaunchBox files some mods under the game's own name
  plus a tag, such as "Super Smash Bros. Melee (Slippi)", and the match key ignores
  tags. Update SpinDoctor: when entries tie, the one whose title has no tag of its own
  (then the older release) wins. If a wrong match is already written, fix those
  fields or pin the right ID with `config game-override`, then refetch.
- **A LaunchBox wheel logo says "logo of the … version"** (or `--report`'s
  `wheel_borrowed_from` names a platform): the game's own LaunchBox entry has no Clear
  Logo, so it came from the same game, by the same developer or publisher, on that
  platform. If it's still the wrong game, delete the picture and pin the right ID with
  `config game-override`. A game whose other versions have no developer or publisher,
  or none in common, gets no logo this way: try another `--source`.
- **A game gets another season's or episode's logo or details** ("Season One" with
  "Season Two"'s logo, from LaunchBox, libretro or TheGamesDB): a close title must
  have the same numbers, and older versions counted only digits and Roman numerals, so
  "Season One" and "Season Two" both had none. Update SpinDoctor: the words zero to
  twenty count too, and "Season 2" still matches "Season Two". Ordinals don't count,
  so a game whose only entry says "The Complete First Season" now gets no match, nor
  does "Part I" (a lone I isn't read as a numeral) against "Part One", or a number
  word glued to another word on one side only ("Sixgun" / "Six-Gun"): add its logo by
  hand or try another `--source`. Delete a wrong picture already written before
  fetching again, as `fetch-media` skips games that have one.
- **`--source libretro` finds nothing:** the wheel may have no known repository
  (set one with `config system set "<wheel>" --libretro-system "<Maker> - <System>"`,
  as named at github.com/libretro-thumbnails), or the system may have no folder for
  that type (many have no logos). After GitHub's anonymous limit of 60 listings an
  hour, only exact file names are found until the hour is up.
- **`--source arcadedb` finds nothing:** it asks only for games named like a MAME
  set (`pacman`); a wheel whose database uses titles ("Pac-Man (Midway)") sends
  nothing. Check the set at `adb.arcadeitalia.net/?mame=<set>`: some machines (many
  Naomi discs) have no video there.
- **Matched game, no media URL:** provider search results can be sparse.
  Use the current release, check the detailed provider lookup, try another
  configured source or import local media. Not every provider supplies videos/themes.
- **A fetch uses up the monthly allowance:** every game looked up costs
  provider requests (`config verify-credentials` shows what's left). `fetch-media`
  looks up only games missing one of the `--types` you name, so name the ones you
  need (`--types wheel`) instead of the default ten. With `--output-dir`, a file is
  missing only when it is in neither HyperSpin's `Media` nor the output folder, so a
  re-run skips what is already staged. A dry run makes the same lookups (cached for
  the apply), so preview a few games with `--game` first.
- **Every game needs its own year, maker or genre, and no source has them** (mods,
  homebrew): `batch-edit --set` gives every game it picks the same value. Put the
  details in a CSV (a `game` column plus `year`, `manufacturer`, `genre` …) and run
  `batch-edit --system <wheel> --from-csv <file>`, then again with `--apply`
  ([filling game details from a list](workflows.md#filling-game-details-from-a-list)).
  A game it lists as not in the database is misspelled or named by its description:
  the `game` column takes the game's `name` from the list, and the run shows the
  name it may mean.

## Media and wheels

| Symptom | Check / action |
|---|---|
| Video plays with no sound | HyperSpin's player plays an MP4 whose sound isn't AAC silent, on Windows 10 too: on a real cabinet, 272 wheel videos with MP3 sound played silent in HyperSpin 1.5.1 and played with sound once it was converted to AAC. SpinDoctor treats every sound but AAC this way (AC-3, Opus, PCM …), as `fetch-media` does when it converts the videos it downloads. `doctor` (Silent videos) and `check-videos --all` list them per wheel with their sound's codec, reading the first sound track in the MP4, M4V or MOV (no ffmpeg). `check-videos --all --apply` converts the sound to AAC (128 kb/s) with ffmpeg: an H.264 picture is copied, not re-encoded, each original is kept, and `check-videos --undo --apply` puts the originals back. `media-add` and `media-scan --apply` bring videos in as they are, so run `check-videos` after importing videos from another scraper. A video with no sound track isn't listed (it needs a new video), and FLVs aren't checked. |
| A wheel video doesn't play | HyperSpin's player plays only H.264 in an MP4. Older and newer clips can hold another picture (MPEG-4 Part 2, HEVC, AV1 …) under the same `.mp4` name. `doctor` (Video formats) and `check-videos --all` list them per wheel with their format, reading a few header bytes (no ffmpeg). `check-videos --all --apply` re-encodes them to H.264 with ffmpeg at a quality that looks the same (x264 CRF 16), fitted into 1920x1080 and never enlarged; AAC sound is copied, any other becomes AAC. Re-encoding uses most of the processor, so run it when nobody is playing. Each original is kept, and `check-videos --undo --apply` puts the originals back. For the intro video, use `introvideo convert`. |
| Video black, sound plays | HyperSpin's player shows an H.264 video black when its header sets `constraint_set5`, a flag that was reserved in older H.264 (some scraped videos set it, such as ScreenScraper clips of PlayStation Vita and Commodore 64 games). `doctor` (Black videos) and `check-videos --all` list them, reading a few header bytes (no ffmpeg). `check-videos --all --apply` clears the flag with ffmpeg's `h264_metadata` filter: the streams are copied, nothing is re-encoded, and `check-videos --undo --apply` puts the originals back. `fetch-media`, `media-add`, `media-scan --apply` and `generate-media put-in` clear it in the videos they bring in, and warn when ffmpeg is missing. `constraint_set4` alone plays. |
| A game plays an older or shorter clip than the `.mp4` in its Video folder, or a video `check-videos` flagged as black or silent plays fine | When a game's Video folder holds both `<game>.flv` and `<game>.mp4`, HyperSpin plays the `.flv`: on a real cabinet running HyperSpin 1.5.1, a Pinball table played its 19-second `.flv` with sound, not the 1-minute `.mp4` with AC-3 sound beside it, and a HyperSpin forum user who put old `.flv` and new `.mp4` snaps in one folder found the same. Older builds judged the `.mp4`. Current builds leave it out of `check-videos` (which names it) and `doctor`'s Black videos, Video formats and Silent videos (which count it), and go by the `.flv` for the theme video shape check, `theme-fill`'s video box, the idle tour's video lengths, `inspect` and `generate-media`'s Main Menu clips. To have the `.mp4` play, move the `.flv` out of the Video folder. |
| Steam trailer is very short/silent/truncated | Use a current release and compatible ffmpeg; inspect full duration and audio streams. HLS quality/segment failures can produce a seemingly successful short file; retry a supported lower quality if needed. |
| `fetch-steam-media` says "HLS output looks truncated" | It compares the download's length (read with ffprobe) with the length Steam lists for the trailer, the `M:SS` in the candidate list, and warns when it is more than 2 s or 5 % short of it ("12s — the trailer is listed as 1:00"): re-run with `--overwrite --apply`, try another `--hls-quality`, or pick a different candidate index. A trailer that is short on Steam too (a whole 0:27 trailer) is not flagged. When Steam lists no length, it warns under 30 s or 5 MB ("expected ≥30 s / 5 MB for a full trailer"); if the file plays to its end with sound, it is whole and the warning can be ignored. |
| `fetch-steam-media --types wheel` offers only the "header" banner (a 460×215 picture with a background), no "clear logo" | The clear logo is the game's transparent Steam library logo (`logo.png`). SpinDoctor asks Steam for it at the game's store asset folder and the older CDN address, and offers it as candidate 1 when either answers. Newer games keep their art in hashed folders (`…/apps/<id>/<hash>/header.jpg`) that no Steam store API names for the logo, so they get the banner only: take a clear logo from LaunchBox (`fetch-media --source launchbox --types wheel`) or another source instead. |
| `fetch-steam-media --types wheel` says "Steam's clear logo shows nothing, so it isn't offered", or offers a "clear logo (near-black)" | Some games' Steam `logo.png` is an empty picture: every pixel (or nearly every one) is transparent, so the wheel would show nothing. SpinDoctor downloads the logo it finds and looks at its pixels; an empty one is left out and the header banner becomes candidate 1. A logo whose visible part is nearly all black (black lettering) is still offered, marked "near-black", because it all but disappears on a dark wheel: on a light theme it is fine, otherwise pick the banner (`--wheel-index 2`) or take a clear logo from LaunchBox (`fetch-media --source launchbox --types wheel`). The GUI's Steam panel shows the same note on its status line. |
| Missing duration but playable file | Built-in header reader covers MP4/M4V/MOV; install ffprobe for other formats. |
| Zero-byte “present” media | Current audit treats it as missing; fetch-media can re-download. Check failed/partial downloads. |
| A downloaded logo stays huge, or `fetch-media` logged "PNG conversion failed … cannot identify image file" | The file is a PNG with a damaged optional chunk (a bad checksum on its color profile, `iCCP`), which Pillow refuses whole. Current builds read it without the damaged chunks, save it without them and fit it as usual; a download that still can't be read as a picture counts as failed, and nothing is left in the slot. On an older build, run `fetch-media … --overwrite --apply` for that game again after updating. |
| Local videos never play | Inspect `[video defaults] path=`. A redirect replaces the wheel's own Video folder, with no per-game fallback. |
| Videos or stills in SpinDoctor's blank theme play stretched (4:3 a third too wide on a 16:9 screen) | Blank themes from older `theme-fill` builds have the whole 1024×768 canvas as their video box, which HyperSpin stretches to the screen. Current builds size the box to each video's shape on HyperSpin's `[Resolution]`; `theme-fill --system <wheel> --refit --apply` (add `--default` for `default.zip`, or `--system "Main Menu"`) re-sizes the blank themes already there and leaves other themes alone. [Guide](synthetic-wheel-media.md#blank-fallback-themes). |
| Empty wheel despite valid RL ROMs | HyperSpin `roms_only` uses its own path/extensions; RL validation alone does not satisfy that filter. |
| Game videos look stretched (too wide or too tall) | HyperSpin stretches a theme's 1024×768 layout to the screen. With `forceaspect="both"`, `"none"` or `"horizontal"` the video (or the `.png` still in a game's Video slot) fills its `<video>` box whatever its own shape; with no `forceaspect` it keeps its own shape on the 1024×768 canvas, so a 16:9 screen plays every clip a third too wide whatever the box. Set `forceaspect="both"` and give the box the videos' shape on screen: `w` × (screen width ÷ 1024) : `h` × (screen height ÷ 768) = video width : height (on 1920×1080, `w` × 1.875 : `h` × 1.406). A picture at a console's own pixel grid (a 320×200 computer screen, a 304×224 arcade snap) is meant to be 4:3. A basic full-screen box plays 4:3 videos at 16:9, and tall two-screen DS or 3DS clips very wide. A game with its own `Themes/<game>.zip` plays its video in that theme, not the wheel's `Default.zip`; the Main Menu plays each wheel's in `Media/Main Menu/Themes/<wheel>.zip`. One box can't fit videos of two shapes: give the games of the other shape their own copy of the theme, with a box of their shape. `doctor` (Theme video shape) lists the Main Menu and wheel themes that do this, judged by the games that use them, and per wheel the games whose own theme does: 10% or more out of shape warns, 5-9% is listed. |
| No game on a wheel shows its video or still, only the theme's artwork, though the files are in its Video folder | HyperSpin shows a game's video, or the `.png` still in its Video slot, only in its theme's `<video>` box, so a theme whose `Theme.xml` (the one at the zip's root) has no `<video>` element shows none for any game that uses it; a `<video>` inside an XML comment doesn't count. Add a `<video>` element with the videos' shape on screen (as for stretched videos above) and `forceaspect="both"`; its `x` and `y` are the box's center on the 1024×768 canvas. Or use a theme made for the system. `doctor` (Theme video shape) warns about a wheel's `Default.zip`, or the Main Menu's, with no `<video>` when games with a video or still use it, and lists the games whose own `Themes/<game>.zip` has none (a game's own theme may be made without a video on purpose). A theme zip that can't be read is named there too ("damaged themes"): put a good copy in its place. |
| A theme's frame art (a TV, a handheld's case) moved, or covers part of the video, after its video box was moved or reshaped | The theme's `Video.png` is centered on the box's `x`, `y` plus `overlayoffsetx` / `overlayoffsety`, so it moves with the box. Change the offsets by the same amount the other way, and check that the art doesn't cover the new box: [theme overlays](cabinet-architecture-reference.md#video-slots-and-theme-overlays). |
| HyperSpin looks soft or blurry on a large screen | `[Resolution]` in `Settings/Settings.ini` is the size HyperSpin draws at; it scales that picture to the screen and never changes the display mode. Set it to the screen's own size, with HyperSpin closed: [screen size](cabinet-architecture-reference.md#screen-size-and-hypersearch). |
| TV snow or "No Video" plays for a game | HyperSpin plays `Media/Frontend/Video/No Video.flv` when a game has no video. `generate-media list` shows which; `placeholders --no-video-clip` makes a clearer clip. [Guide](generate-media.md). |
| A still from `generate-media record --screenshots` shows a black or loading screen, and a longer `--settle` made no difference | Older builds ignored `--settle` for stills and took them right after `--wait`. Now a still waits up to `--settle` for a picture that isn't black or nearly black, and one still nearly black then isn't saved. A loader, notice or test screen that shows a picture (a cassette counter, a legal notice) can't be told from the game: give those games a longer `--wait`. |
| A video from `generate-media record` is black but for a loading icon in a corner | Older builds saved it: a picture is black only when 99.99% of it is dark, and the turning icon kept the take from standing still. Now a take in which nothing but a spot ever lit up (less than 5% of the picture, in a box too small to be a game) isn't saved: "the picture was nearly black". `--settle` doesn't wait past such a loader, since it moves: give those games a longer `--wait`. [Guide](generate-media.md#recording-games). |
| Reports call a game's media missing though a file is there | Only a SpinDoctor placeholder or drawn title is (`inspect` says so); real media replaces it. `generate-media remove` takes placeholders out. |
| A `spindoctor-placeholders*.json` still names drawn titles or clips that real media replaced | Older builds took an entry out only when `generate-media remove` deleted its file, so `media-scan --apply`, `fetch-media`, `media-add` and `put-in` left a replaced placeholder listed. Harmless while the new file's size differs, but a real file of the same size counted as missing media. Current builds take the entry out on import (undo puts it back). For older lists, `generate-media tidy --all` lists the stale entries and `--apply` takes them out; no media file changes. [Guide](generate-media.md). |
| A drawn wheel title keeps its subtitle's dash inside a line ("Assassin's Creed" / "III - Liberation") or leaves "The" alone on one | Drawn by an older build, which broke at the dash only when that cost no letter size. Current builds start each subtitle on a line of its own: draw the wheel's titles again with `generate-media wheel-pictures -s <wheel> --redraw --apply`, then put the batch in. [Guide](generate-media.md). |
| A drawn wheel title lost a bracket that is part of the name and shows a stray ")" ("Deadliest Dem(o(li)ti)on" drawn "DEADLIEST DEMTI)ON"), or a game's episodes all draw the same title | Drawn by an older build, which took any bracket for a "(USA)"-style tag, even one glued to a word, and dropped "(Episode 1)" like a region. Current builds drop only a bracket after a space or another tag that holds no other bracket, and keep "(Episode 1)", "(Chapter 2)" and "(Ep. 3)" as they keep "(Disk 2)". Draw the wheel's titles again with `generate-media wheel-pictures -s <wheel> --redraw --apply` (the whole wheel, so they keep one letter size), then put the batch in. [Guide](generate-media.md#wheel-pictures). |
| A game starts on the wheel's launch screen, or a plain one, not the one `generate-media launch-screens` made | RocketLauncher reads a game's fade pictures from `Media\Fade\<wheel>\<game>`, named by the game's database name; a clone without its own shows its parent's. Check that the folder is the game's name on the wheel and that fade is on (`Fade_In=true`). [Guide](generate-media.md#launch-screens). |
| A launch screen shows its background but not the game's logo, box or cartridge | RocketLauncher looks for Layer 2 by the name `Fade_Layer_2_Prefix` gives, in the wheel's `Settings\<wheel>\RocketLauncher.ini` or, with `use_global`, in `Global RocketLauncher.ini`; fade setups often set `Extra Layer 1 - Console`. A `Layer 2.png` made by hand, or before the setting changed, isn't read. `launch-screens` names Layer 2 by the setting (the dry run says the name), and `put-in` skips a batch's Layer 2 made under another name: make it again. [Guide](generate-media.md#launch-screens). |
| `generate-media record` saves nothing | Its reason is in the output: black or frozen picture, another window in front, or the game closed. Try a longer `--wait`; close overlays; black on every game means the capture can't see that display mode. |
| A video or still from `generate-media record` is a strip of the game (only a score bar, the top of a dark scene) | Older builds' `--crop auto` cut the take down to whatever lit up during it, so a game that stayed dark apart from that strip became the strip. Current builds drop only black bars that are the same on both sides and keep the game's whole screen. Record the game again (`-g`), or with `--crop 4:3` or `--crop full`. [Guide](generate-media.md#recording-games). |
| `generate-media record` stops at once | A key, control-panel button or mouse click stops it. Leave the PC alone, and check for a stuck button. |
| `generate-media record` lists an entry as "not a game" | It is never launched: it is one of SpinDoctor's `install-tools` helpers (Shut Down Cabinet, Refresh All …) or an entry that shuts down, restarts or leaves the PC, which launching it would do. The reason says what gave it away: its PCLauncher program (a helper's `.bat`, `shutdown.exe`, a program given `restart` or `shutdown`) or its name. On a PCLauncher wheel a power word alone ("Exit", "Shutdown", "Reboot") counts too, so a PC game with only such a name has to be recorded by hand. A PC game is listed too when its PCLauncher program is an uninstaller, installer, runtime installer or crash handler instead of the game (`unins000.exe`, `setup.exe`, `vcredist_x64.exe`, `UnityCrashHandler64.exe`, judged by how the file name starts, so `Installation01.exe` and `GameSetup.exe` still run). Run the `spindoctor pc-fix-exe` command its reason gives: it shows the program it would set, and `--apply` sets it (`--exe` names another). [Guide](generate-media.md#recording-games). |
| `put-in` or `media-scan --apply` stopped with `[WinError 5] Access is denied: '...tmp' -> '...import-....json'` | Another program (a virus scanner, the search indexer) had the undo record open for a moment. Current builds wait for it and finish the run, with a warning if the record still couldn't be saved. On an older build, run the same `put-in --apply` again for the files it didn't reach. |
| `media-scan --apply` skipped a file as "duplicate target", or its dry run gives a file another game's name | The file's name differs from another game's only in a tag: `(1991)` / `(1995)`, `(PRG0)` / `(PRG1)`, `(PAL)` / `(NTSC)`. Older builds matched names with every `(...)` and `[...]` tag left out, so the game listed first took both files. Current builds give a file named exactly after a game (in any case) to that game. On an older build, copy the skipped file into its game's slot by hand (`Media/<wheel>/Video/<game>.mp4`, `Media/<wheel>/Images/Wheel/<game>.png`). |
| Game hidden or shown as text | Check exact media stem/case/spaces, `wheels_only`, `parents_only`, enabled status and wheel art. |
| A game shows no video or a blank picture though its file is there | The file may hold nothing HyperSpin can show: empty, a few bytes, or text such as a scraper's `NOMEDIA` under a `.mp4` or `.png` name. `doctor` (Media file contents) lists such files and what they hold. `generate-media list` counts those games as missing (Bad pic / Bad video), `record` takes them, and `put-in` or `media-scan --apply` replaces the file, kept for undo. A file of another kind than its name (an MP4 named `.flv`, a JPEG named `.png`) shows, and is only counted. [Guide](generate-media.md#what-counts-as-missing). |
| A recorded video went in beside the game's old still (`<game>.mp4` and `<game>.png` both in its `Video` folder), even with `put-in --overwrite` | HyperSpin plays the video and never shows the still, so it does no harm there. Without `--overwrite`, `put-in` leaves a still the game already has, and current builds say so in the dry run and the summary. With `--overwrite` current builds replace the still: it is kept, and `generate-media undo` puts it back. For a put-in made without it (or by an older build): `generate-media undo --apply`, then `put-in BATCH --overwrite --apply`; for some games only, `undo -s "<wheel>" -g "<game>" --apply`, then `put-in BATCH -g "<game>" --overwrite --apply`. [Guide](generate-media.md#in-short). |
| The Main Menu lists only one system, plus Favorites and the like, after `generate-config --system` | Versions up to 3.12.0 rewrote the menu to list only the system of the run. Put the backup back: `Main Menu.xml.<date>.bak` in `backup_dir\RocketLauncher\Main Menu`, or `Main Menu.<date>.bak` beside `Main Menu.xml` when no `backup_dir` is set. A current release only adds the system. |
| Hidden Main Menu wheels show again after `add-system` or `generate-config` | Older builds rewrote `Main Menu.xml` with names only. Hide them again with `mainmenu hide SYSTEM --apply`; both commands now keep `enabled="False"`. |
| The Main Menu lists only the new system after `add-system` or `generate-config` | `Main Menu.xml` could not be read, for example because of a `&` typed in by hand instead of `&amp;`, and older builds took it for an empty menu. Put the backup back, as above, and correct the line. Current builds stop with an error and leave the file as it is. |
| RocketLauncher says it could not find an `Emu_path` after `generate-config` | Older builds gave a new wheel an emulator section with only a `Rom_Path`, which hides the one in `Global Emulators.ini`. In `Settings\<System>\Emulators.ini` and `Settings\<System>.ini`, delete the `[<emulator>]` section if it has no `Emu_Path`. [Cabinet reference](cabinet-architecture-reference.md#rocketlauncher-settings-and-rom-lookup). |
| `update-db --remove-orphans` says it kept the games and ends with an error | A ROM folder of the wheel is not there, for example because its drive is unplugged, so every game in it looks deleted. Connect the drive, or correct `Rom_Path` in RocketLauncher, and run it again. Other systems of the run are still cleaned up. |
| No letter-jump graphic | Supply `Images/Letters/<character>.png` for visible title initials; run `doctor`. |
| The letter jump skips a letter after games were removed | HyperSpin's letter jump stops only at database entries marked `index="true"` (with `image="<character>"`, the picture it shows), normally the first game of each first character. Older builds deleted the mark with the entry (`game remove`, `update-db --remove-orphans`), so that letter had no stop, and a renamed game took it to the end of the list. Current builds pass it to the next game with the same first character of its description (each digit and symbol counts as its own, "The ..." is under "t"), and a renamed or cloned game adds no second stop. For a list edited by an older build, add `index="true" image="<character>"` to the first game of that letter. [Cabinet reference](cabinet-architecture-reference.md#hyperspin-settings-and-media). |
| Starts on a different letter/game | Inspect `wheel-start`; set first/last/random with HyperSpin closed. |
| HyperSearch's on-screen keyboard is jumbled | Its `Qwerty` layout came out jumbled on a 1920×1080 screen at every HyperSpin `[Resolution]` tried. Set `KeyboardType` to `AtoZ` in `HyperSearch.exe.config` beside `HyperSearch.exe`: [HyperSearch](cabinet-architecture-reference.md#screen-size-and-hypersearch). |
| The bar along the bottom shows another controller's buttons (Xbox A/B/X/Y) | It is Special Art B, `Media/<System>/Images/Special/SpecialB1.swf` on each wheel and the Main Menu. Change the picture in it, or set `active=false` under `[Special Art B]` in `Settings/<System>.ini`: [button bar](cabinet-architecture-reference.md#bottom-button-bar-special-art). |
| Piped `mainmenu edit` commands left the Main Menu in the wrong order | Windows PowerShell 5.1 pipes a byte-order mark before the first line, and older builds called that line unrecognized and saved anyway. `edit` now ignores the mark and saves nothing if a piped command fails; put the menu's backup back. |
| `mainmenu sort year` or `manufacturer` sorted A–Z | HyperSpin's own `Main Menu.xml` lists names only; `sort` now says so and stops. Use `sort alpha`, or `reorder` to move wheels. |
| A game added with `fav add` isn't under the wheel's own Favorites button, or one taken off with `fav remove` is back on the Favorites wheel after `fav rebuild` | Older builds wrote only SpinDoctor's `favorites.json`, never the wheel's own `Databases/<System>/favorites.txt`, and every rebuild imports that list again. `fav add` now writes the wheel's list (`--wheel favorites` for the Favorites wheel only), and `fav remove` takes the game off both and names any other HyperSpin mark (`<System>_Favorites.ini`, `favorite="1"`) that would bring it back. |
| Test launches skew play times, play counts and Most Played | `scrub --stats --keep-game "<game>"` (once per game you really played) clears the rest; `--system` / `--game` clear just some. Add `--backup-dir`, close RocketLauncher, run it with `--apply`, then rebuild Recently Played and Most Played. GUI: Custom Wheels → Reset wheel data. [Workflow](workflows.md#daily-wheel-refresh). |
| Recently Played is empty or misses games, and Windows isn't set to English | RocketLauncher writes the last-played date in the Windows language. Older builds read only English dates and left every other game out; current builds read the month in most European languages, Chinese, Japanese, and Korean. Many languages have no AM/PM sign, so RocketLauncher's 12-hour time doesn't say which half of the day it was: games played on one day can then be out of order. `recent list` names a date it can't read, such as `05/06/2026`, which could be May or June. |
| Recently Played or Most Played lost games or art after a wheel was retired | They read the list and media of the system the statistics name: [retire the old wheels](combined-wheels.md#retire-the-old-wheels). |
| "favorites.json is unreadable", and the Favorites wheel isn't refreshed | The file was cut short, or a hand edit broke it. SpinDoctor leaves it and the wheel as they are, and keeps a copy beside it, `favorites.corrupt-<date>.json`. The message says where the file goes wrong: fix it there, or delete it to start again with no favorites (every rebuild still imports HyperSpin's own lists). |
| Missing synthetic art after move | Verify source media, redirects and mirror mode, then rebuild. Hardlinks cannot cross filesystems; auto mode falls back to copies. |
| `stats-report` shows Sessions `-1` for a game played once (35 for one played 37 times), or RocketLauncher's `Data\Statistics\<System>.ini` has `Number_of_Times_Played=-1` and a negative `Average_Time_Played` (0 and a blank average after two plays) | RocketLauncher saves its play count two below the real number: its first read of a new game's count gets RIni's "no such section" code, -2, and adds 1. Its own Pause menu shows the same numbers. Current builds of `stats-report`, its CSV/JSON exports and `recent list` add 2 to counts from `Data\Statistics` (and `Global Statistics.ini`) and work each average out as total time ÷ real plays. Nothing is written to those files. |
| Custom logo not replaced by installer | Intentional: existing art is preserved. Back it up and remove/replace it deliberately. |
| A game's later disk or side was recorded as "FILE NOT FOUND", "SYNTAX ERROR", garbage or a blank screen | Launched alone, only a game's first disk, side or tape starts it. Current builds don't launch a later part whose first part has a video or still: `generate-media record` copies that to it. For a part recorded before, `generate-media record -s "<wheel>" -g "<its name>" --overwrite --apply --put-in` copies the first part's over it (the old file is kept for `undo`). When no part of a game has media yet, every part is recorded: record its first disk on its own (`-g`) first, and the next run copies that to the rest. [Guide](generate-media.md#games-on-several-disks). |

HyperSpin favorites are per-system lists; `fav sync --apply` makes the
cross-system list follow them ([how](workflows.md#favorites)), and
`fav rebuild --apply` publishes the cross-system wheel. Recent sorts by last
played; Most Played by total time. Both depend on RL statistics and a refresh,
not an always-running SpinDoctor service.

## Cabinet helpers and idle tour

- **Shutdown/restart returns to HyperSpin:** Windows may have refused the action;
  inspect `.spindoctor/toolkit.log`. The helper restarts the frontend on refusal.
- **Exit leaves no taskbar:** Exit To Windows normally restarts Explorer;
  inspect its log before repeating. This affects open Explorer windows.
- **"Failed to load Python DLL ... `_MEI` ..." when HyperSpin or SpinDoctor
  starts:** SpinDoctor 4.0.0's Exit To Windows restarted Explorer with settings
  that name a temporary folder already gone. Sign out of Windows and back in,
  then update SpinDoctor and install the cabinet tools again.
- **Wrong resolution after a game:** the resolution helper reads HyperSpin's
  configured dimensions and makes a live persistent primary-display change.
- **White screen with a gray circle and a white "!" after hours of idle mode:**
  HyperSpin's Flash player ran out of memory. HyperSpin is 32-bit, so it gets
  2 GB. Only restarting HyperSpin frees that memory. `toolkit hyperspin-4gb --apply`
  raises the limit to 4 GB, and the
  [HyperSpin watchdog](hyperspin-watchdog.md) restarts HyperSpin at a quiet
  moment before the limit is reached.
- **Black screen at start-up until a key is pressed:** HyperSpin is stuck on an
  intro video it can't play. It plays `.mp4` and `.flv`. The watchdog logs
  "hasn't reached a wheel" when this happens.
- **Tour never changes consoles:** run `doctor` and
  `toolkit idle-tour --self-test`; confirm multi mode, idle mode, LEDBlinky log
  calls, contiguous startup entries, focus and skip/pause rules.
- **Tour stands still on one game or console:** if the video is over, it presses
  Down by itself after `StallMinutes` (6). Older versions stayed there until
  someone used a control.
- **Tour changes after a spin, not at video end:** duration was unavailable or
  native joystick safety requires landing-only behavior.
- **Tour advances after seconds:** no usable video, so `NoVideoSeconds` applies.
- **Tour advances past a game whose video plays fine elsewhere:** that file
  already played in this visit under another name ("same video as ..." in the
  log), so `SkipRepeatVideos` applies after `RepeatSeconds`; set it to `0` to
  play every video.
- **Main menu plays the console just left again:** the step back is off
  (`ReturnSpinMax=0`), HyperSpin reads a joystick itself, or no key took in
  time ("no Down took on ..." in the log). A pause with nobody touching
  (another program's game, lost focus) keeps the count; real input restarts it.
- **The step back stops on a skipped console:** fewer steps fitted in
  `ReturnSpinMs` than planned ("aimed for ..." in the log); raise
  `ReturnSpinMs` or lower `ReturnSpinMax`. It waits for the next spin there.
- **Screen never sleeps:** tour keys reset Windows' idle timer; set
  `TourMaxMinutes`. See [idle tour](idle-tour.md).
- **Ghost tray icons after exit:** force-killed helpers cannot remove icons.
  Hover clears stale entries; prefer graceful exits. Avoid unreviewed scripts
  that manipulate Explorer's memory or kill unrelated helpers.
- **DS4Windows resurfaces:** keep Start Minimized/Close Minimizes on and
  Minimize to Taskbar off; start it only once. [Controller guide](controller-input.md).

## Intro videos

Set both pool and target paths. Enabled videos live directly in the pool;
`Disabled/` is excluded. Add copies in, remove retires, restore re-enables.
Check accepted extensions and actual playable content.

If logon swap fails, test `introvideo swap` manually (preview, then Apply).
`introvideo list` says whether auto-run is on or out of date; **Turn on** or
**Update** on the Intro Video page (`introvideo install-autorun --apply`) writes its files and task again.
Task registration is Windows-only and separate from startup wheel refresh.

- **Black screen at start-up until a key is pressed:** HyperSpin is stuck on an
  intro it can't play; its log ends at "Playing intro video". HyperSpin plays an
  FLV, or an MP4 with H.264 video and AAC sound. The swap copies the file as it
  is, so an MKV renamed `.mp4` is still an MKV. `introvideo list` (or `doctor`)
  names each video HyperSpin can't play and why, and says when `Intro.mp4` is
  one. The swap skips those videos; `introvideo swap --apply` puts one it can
  play in place now. `introvideo convert --apply` (**Convert** on
  the GUI's Intro Video page) turns the skipped ones into MP4s HyperSpin
  plays: an H.264 picture is copied as it is, and any other (AV1, VP9, HEVC) is
  re-encoded at a quality that looks the same, fitted to HyperSpin's screen.
  Each original moves to `Disabled\`. See
  [managing intro videos](workflows.md#managing-intro-videos).

A console's own start-up logo (Game Boy, PlayStation, GameCube) is the emulator's
setting, not HyperSpin's. `boot-intros list` shows it for each emulator. If it is
on but no logo plays, the boot ROM or BIOS isn't where the emulator looks (the
**Boot ROM / BIOS** column names it); if it changes back by itself, the emulator was
running and wrote its settings on exit. See [start-up logos](start-up-logos.md).

## Launch tests

- **Ranked wheels refuse unfinished test:** run `test --recover`; do not erase
  the active marker. Recovery closes owned processes and takes the cut-off
  launch out of the statistics. If it says the run can't be finished, follow
  what it says: connect the drive, or delete the marker it names.
- **Game works manually but test fails:** inspect its screenshot, RL log and
  selected emulator. Raise launch timeout for slow extraction; distinguish
  helper EXEs from the actual game using `test_helper_processes`.
- **"RocketLauncher closed after N seconds, but Game.exe, which it started, is
  still running":** RocketLauncher waited for a launcher, not the game: a
  PCLauncher `Application` that is a script, a `.bat` or a program that starts
  the game and quits. From HyperSpin the wheel comes back while the game keeps
  running. Two seconds after RocketLauncher closes, SpinDoctor looks again for
  what the launch started, including programs whose launcher has already
  quit, and closes them; the game fails, and `generate-media record` saves
  nothing. Set PCLauncher's `AppWaitExe` to the program named (or a
  `FadeTitle` for its window), so RocketLauncher waits for the game. Older
  versions said "Game didn't start" (or "Game closed by itself") and could
  leave the game running through the rest of the run.
- **"Left running: Game.exe, which opened during the launch":** a new program
  opened a window while the game was starting, and nothing ties it to the
  launch. It may be yours, so SpinDoctor doesn't end it. When it is the game
  (started by a store or launcher SpinDoctor doesn't know), set PCLauncher's
  `AppWaitExe` to it: then the test closes it, and so does RocketLauncher.
  Older versions ended every program that opened a window during a launch.
- **False log/window error:** inspect first, then narrowly configure ignored
  log substrings/helper processes/error-window rules. Do not blanket-ignore errors.
- **"Pop-up window appeared" for a game whose starter answers its start box**
  (in `test` or `generate-media record`): a dialog box with no error word in its
  title may stay `test_popup_grace` seconds (5) while the game keeps running.
  If the starter answers it later than that, raise it
  (`spindoctor config set test_popup_grace 10`). A box nobody answers stays a
  failure: answer it in the game's starter or RocketLauncher module.
- **"Pop-up window appeared: 'ERROR'" and nothing about what the box said:**
  the reason quotes a box's own words after its title (`saying "Required game
  data file not found: …"`) when they can be read. A box the game draws itself
  (no Windows controls in it) can't be read: start the game by hand to see it,
  or look in the emulator's or game's own log.
- **"Screen looked black" for a game that plays fine:** the screen was black
  at every look: the first when the game was judged, then
  `test_black_rechecks` more (3), `test_black_recheck_gap` seconds apart (2).
  A game that stays dark longer between scenes, or loads for longer, can still
  be caught: raise the count or the gap (`spindoctor config set
  test_black_rechecks 6`), or `--seconds`. A game that draws in a mode
  screenshots can't capture stays black at every look. Older versions judged
  one look, so a game caught in a fade between two scenes warned.
- **HyperSpin startup timeout:** check live `log.txt`, intro behavior and
  `test_hyperspin_timeout`; skip-intro depends on logged state.
- **HyperSpin's log says "Error intializing joysticks"** (HyperSpin's own
  spelling): HyperSpin 1.5 logs it at every start, right after the intro
  video, whatever is plugged in. Its own joystick reader didn't start. It costs
  no start-up time, and it matters only when HyperSpin reads a joystick itself
  (`[P1 Joystick]` or `[P2 Joystick]` `Enabled=true` in HyperSpin's
  `Settings\Settings.ini`). Menus driven by keys (a keyboard encoder, or a pad
  mapped to keys) aren't affected. With both `Enabled=false`, `test
  --with-hyperspin` leaves the line out; with either on, it warns and says
  those joystick controls won't work. If they do move the wheels on your
  cabinet, add the line to `test_ignore_hyperspin_log`. Older versions warned
  "its log has 1 error line(s)" for it on every HyperSpin 1.5 cabinet.
- **HyperSpin's exit menu shuts the PC down, and `test --with-hyperspin`
  closes HyperSpin:** `[Main] Exit_Action` in HyperSpin's
  `Settings\Settings.ini` decides what the exit menu's Yes does: `exit` quits
  HyperSpin, `shutdown` turns the PC off. A run (or `test --recover`) leaves
  through that menu (Esc, then Enter) only with `Exit_Action=exit`,
  `Enable_Exit=true` and `Exit_Default=yes`. With any other value, or none, it
  sends HyperSpin no key: it closes HyperSpin's window (or ends HyperSpin if it
  doesn't close), which doesn't run HyperSpin's own exit steps, and tells
  LEDBlinky the frontend quit. Older versions always pressed Esc, then Enter,
  so on a cabinet set to shut down from its exit menu the end of a run turned
  the PC off.
- **`generate-media record` stopped: "games in a row didn't start":** the
  emulator or its module is most likely failing for every game (a missing BIOS,
  a file it downloads on a game's first start while the PC is offline, a broken
  setting). Start one of those games from HyperSpin, fix what goes wrong, then
  `generate-media record --resume --apply`. `--stop-after-failures` sets how
  many in a row (5; 0 = never).
- **New saves/configs remain:** default cleanup is `report`. `remove` backs up
  eligible newly created files; existing files are never cleanup candidates.
  Older versions also counted wheel media or lists another program added to
  HyperSpin's `Media` or `Databases` during the run as the game's files, and
  `remove` moved them to the run's backup folder; those two folders are now
  never looked in.
- **An entry is skipped as "not a game":** a Toolkit helper or a shut down,
  restart or exit entry, which testing it would carry out. It is never
  launched, even on a wheel named with `--system`. A PC game is skipped so
  when its PCLauncher program is an uninstaller, installer, runtime installer
  or crash handler (`unins000.exe`, `setup.exe`, `UnityCrashHandler64.exe`):
  run the `pc-fix-exe` command its reason gives.

[Test workflow and reports](workflows.md#launch-tests).

## Controls and guns

| Symptom | Check / action |
|---|---|
| Coin/Start fails in one game | Check game-specific device-only binds and effective AHK remap; bind to the key the emulator actually receives. |
| A MAME driving game won't brake from the panel, or one button does two things in it | Its cfg may keep only a steering wheel's axis for a pedal (increment `NONE`), or put two inputs on one key. `doctor`'s **MAME driving keys** check lists both; set the key in the game's Tab > Input (this Machine). Keys a driver gives its own inputs (often player 2's) never reach a cfg: check that menu too. |
| A MAME control does nothing on the panel, or one press does two things, though the game's cfg and `default.cfg` look right | The driver may give the control a key of its own (`PORT_CODE`: Z, Space, Shift, Alt), which no cfg names and `default.cfg` can't move, or an input the cfg never names still has MAME's default key. `spindoctor mame-inputs <game>` (or `--wheel <wheel>`) runs MAME with no window and lists the keys MAME really uses, with controls on keys the panel doesn't send and keys two controls share; move them in the game's Tab > Input (this Machine). |
| Panel stops working while a controller is on | Some emulators read one input source: [panel and controller together](controller-input.md#panel-and-controller-together). |
| Every game in one MAME loses panel keys | Inspect `default.cfg` for 0-byte/empty maps and a preserved controller/backup map. `doctor` warns about vulnerable old MAME pad codes; repair from a known-good map while closed. |
| Daphne volume key pauses/quits | A zero key slot in `dapinput.ini` can match unmapped media keys. Assign valid deliberate SDL keys; back up first. |
| PS4 pads do nothing in Xbox games | Cxbx-R misses a virtual Xbox pad that appears as it starts: [bind the real pads](xbox.md#ps4-pads). |
| Panel or pad does nothing in 3DS games | Azahar binds each button to one source, so its profile is the panel or the pad; the module can pick per start: [3DS panel and pads](nintendo-3ds.md#panel-and-pads). |
| PS4 pad does nothing in DS games (melonDS) | melonDS binds the pad by SDL's raw joystick numbers, with the D-pad as buttons: [DS panel and pad](nintendo-ds.md#panel-and-pad). |
| Panel does nothing in PS2 games on PCSX2 2.x, but the PS4 pad works | PCSX2 2.x reads keys only while its game window has the keyboard, and after a start from a frontend the focus can drop to no window: [keep the focus on it](playstation-2.md#panel-and-pads). |
| Coin or start buttons do odd things in Jaguar games on BigPEmu (press a game button, open a chat box), or a PS4 pad stops working after re-pairing | BigPEmu's default keys are letters a keyboard encoder sends for other buttons, and it binds pads by DirectInput instance GUID: [Jaguar panel and pads](atari-jaguar.md#panel-and-pads). |
| The panel's stick does nothing in SAM Coupe games, Commodore 64 players come out swapped, or a C64 game can't get a Y or N | SimCoupe has no keys for its joysticks (the SAM reads them as number keys), WinVICE's keysets follow each game's `DefaultJoyPort`, and a keyset's letters don't type: [SAM Coupe panel](computer-wheels.md#panel), [C64 players](computer-wheels.md#two-players-on-the-panel), [keys that can't type](computer-wheels.md#keys-that-cant-type). |
| Panel buttons do odd things in Flycast (open its menu, fast-forward), player 2's controls do nothing, or fighting games feel slow on the stick | Flycast's default keys clash with a keyboard encoder, the keyboard drives one port unless it is set to all ports, and keys move the analog stick over about 0.1 s: [Flycast panel and pads](sega-dreamcast-naomi.md#panel-and-pads). |
| A Model 2 driving game takes Start and Coin from the panel but doesn't steer, speed up or brake | Its `CFG\<set>.input` has the "analog input" boxes checked, so those controls ignore keys: [uncheck them](cabinet-architecture-reference.md#sega-model-2-driving-games-that-ignore-keys). |
| Saturn keys are right in most games but wrong in a few, or an SSF setting doesn't take for one game | SSF keeps each game's settings, keys included, in its own file once the game has run, and uses it over `SSF.ini`: [SSF per-game settings](cabinet-architecture-reference.md#ssf-per-game-settings). |
| PSP keys are right in most games but wrong in one, or a change to PPSSPP's `controls.ini` doesn't reach one game | A game's own `<game ID>_ppsspp.ini` replaces the whole key map, and one without `[ControlMapping]` gets PPSSPP's factory keys: [PPSSPP per-game files](cabinet-architecture-reference.md#ppsspp-per-game-files-and-the-memory-stick). |
| Panel or pad does nothing in Amiga CD32 games (WinUAE) | WinUAE 3.x drops every custom input bind in a config RocketLauncher loads as it starts it, so the ports fall back to a mouse and the numeric keypad: [Amiga CD32 controls](#amiga-cd32-controls-do-nothing-winuae). |
| Taps do nothing in Vita games, or panel buttons press odd Vita buttons | Vita3K takes the mouse as touch (left button front, right button rear), but `Hide_Cursor=true` hides the pointer; its default keys are letters a keyboard encoder sends: [Vita panel and pads](playstation-vita.md#panel-and-pads). |
| DSi games (melonDS DS core) show no stylus, only a white square, or a button combination closes the lid | RetroArch hides the Windows pointer in full screen: [the stylus pointer](nintendo-dsi.md#the-stylus-pointer). The lid is Y while L2 is held, the microphone L3: [DSi panel and pad](nintendo-dsi.md#panel-and-pad). |
| Touches land above or beside the tip of a custom stylus pointer (`Hide_Cursor=custom`) | Windows clicks at the cursor file's hotspot, not where its picture's tip is drawn. Set the hotspot on the tip with a cursor editor, in every size the `.cur` file holds: [custom cursors](cabinet-architecture-reference.md#pause-menu-bezels-and-cursors). |
| Games see four PS4 pads, or "pad 2" is sometimes a copy of pad 1 | Games see the real pads and DS4Windows' copies of them: [hide the real pads with HidHide](ps4-pads.md#each-pad-once-hidhide), then check the emulators' [pad numbers](ps4-pads.md#pad-numbers). |
| PS4 pads do nothing in RetroArch, though Windows lists them | RetroArch's `sdl2` joypad driver may list no DS4Windows pads: use `dinput` ([emulators and the copies](ps4-pads.md#emulators-and-the-dualshock-4-copies)). |
| RocketLauncher's Pause menu doesn't save or load a state in a RetroArch game | It presses RetroArch's default state keys (F2, F4, F6, F7), which the system's config may have moved or set to `nul`: [keep them bound](cabinet-architecture-reference.md#rocketlaunchers-retroarch-module). |
| A turned Atari Lynx game shows upright, but the stick moves it a quarter turn off, or every Lynx game shows sideways after a RetroArch move | The module's `Rotation` turns only the picture; the Handy core's own `handy_rot` turns the D-pad too: [turned games](cabinet-architecture-reference.md#options-for-one-wheel-or-one-game). |
| PS4 pads do nothing in EKA2L1 (N-Gage), though its key file binds them | The `SDL2.dll` that comes with it (2.0.20) lists no DS4Windows pads: [N-Gage panel and pads](nokia-ngage.md#panel-and-pads). |
| An N-Gage 2.0 game ignores the panel's buttons in its menus (only the soft keys work) | These games confirm with OK, not 5: bind OK (167) to the main button ([N-Gage 2.0 games](nokia-ngage.md#n-gage-20-games)). |
| PS4 pads do nothing in an emulator bound to the panel's keys (MAME, Model 2, Project64, Supermodel), or a pad bind there took a panel button away | It holds one input per control, or reads only Xbox pads: [let the pads press the panel's keys](ps4-pads.md#pads-as-panel-keys). |
| A DS4Windows or AutoHotkey key profile does nothing in an older MAME, HBMAME or MESS | Raw input doesn't see keys a program sends: [`keyboardprovider dinput`, or a newer build](ps4-pads.md#builds-that-ignore-keys-a-program-sends). |
| The second PS4 pad does nothing in HyperSpin's menus | Its controller in HyperSpin's Auto Profiles rule has no profile: [both pads in the menus](ps4-pads.md#the-frontends-menus-with-both-pads). |
| PS4 pad buttons do nothing in an AHK key profile that reads the pads, though its panel keys work | The profile runs inside RocketLauncher, which is on HidHide's allow list, so it also sees the real pads, first in the list and with no buttons: read only DS4Windows' copies ([PS4 pads](ps4-pads.md#each-pad-once-hidhide)). |
| DemulShooter not found | Set its explicit path, verify the installation and run detection. |
| Gun fails after configure | Check target, per-game ROM requirements, native RL gun settings and duplicate User Functions startup. |
| Gun audit says partial coverage | Only some games/emulators have recognized direct startup. Indirect scripts may work but are not proof for the inspector. |
| Player 2 gun controls player 1 | Supermodel needs raw input and distinct numbered mouse bindings; device order can change. |
| Sinden's `Lightgun.exe` finds no gun, though Windows lists it | Windows' camera privacy setting for desktop programs is off: [Sinden on Windows](lightgun.md#sinden-on-windows). |
| The wrong gun is player 1, or player 2 has no gun in DemulShooter or PCSX2 games | Sinden's Auto picks guns by firmware color, and each emulator names a gun by its own device name: [player 1 and player 2](lightgun.md#player-1-and-player-2). |
| MAME's crosshair flashes or jumps to a corner while the gun is held still | Sinden 1.x's Anti Jitter reports the gun off the screen: [turn it off](lightgun.md#anti-jitter-in-1x-makes-mames-crosshair-flash). |
| Player 2's gun stopped working in every MAME gun game | MAME saved its binds empty after a game played with that gun unplugged: [MAME and guns](lightgun.md#mame). |
| Shooting off the screen doesn't reload in a MAME gun game | It needs `offscreen_reload 1` in the game's own INI, in the folder `inipath` names: [MAME and guns](lightgun.md#mame). |
| No white border in a gun game, and the gun aims badly | Sinden's border is off, or under an exclusive full screen: [the border](lightgun.md#the-border). |
| A gun's Coin button opens Supermodel's service or test menu | `InputServiceA`/`B` or `InputTestA`/`B` is on that key: [Model 3](lightgun.md#two-guns-model-3-and-sinden). |
| Aiming high opens Mesen's menu bar | Mesen 0.9.9 shows it for the top 30 pixels in full screen: [Mesen](lightgun.md#nes-mesen). |
| A Demul gun game started from a `.bat` shows an error after about 15 s, or Coin and Start do nothing | `AppWaitExe` must name the program the `.bat` starts, with `HideConsole=true`: [RocketLauncher wiring](lightgun.md#rocketlauncher-wiring-for-gun-wheels). |
| Gun software or DemulShooter still runs after a game | A failed `Run` in User Functions skipped the teardown after it: [RocketLauncher wiring](lightgun.md#rocketlauncher-wiring-for-gun-wheels). |
| Super Scope starts single-shot | Snes9x turbo starts off; toggle after load and use matching automatic recoil. |
| PC Engine games have no turbo button to hold, or a turbo option does nothing (RetroArch's Beetle cores) | The cores' turbo is an on/off switch (RetroPad X and Y), older `pce_pN_turbo_*` names are ignored, and a game's own `.opt` file replaces the core's: [PC Engine turbo](cabinet-architecture-reference.md#pc-engine-turbo-beetle-cores). For turbo while held, use [a key profile](controller-input.md#hold-to-fire-turbo). |
| PC Engine games switch to 6-button mode by themselves ("6-button mode selected for pad 1") | RetroPad L2 is the Beetle cores' Mode Switch, and a PS4 pad's L2 trigger presses it: [switch it off with a core remap file](cabinet-architecture-reference.md#pc-engine-turbo-beetle-cores). |
| A hotkey in an AHK key profile does nothing | RocketLauncher's menu navigation keys replace a plain `key::` in an Internal profile. `doctor` lists them; write `*key::` or a remap (`key::other`). |
| No key in an AHK key profile works for a game, or a whole wheel's remaps stopped | RocketLauncher loads only `Profiles\AHK\<System>\<game>.ahk`, `<System>\<emulator>.ahk`, `<System>.ahk` or `_Default.ahk`, by those exact names, so a profile skips silently once its wheel or game is renamed. `doctor`'s **Keymapper profiles** check lists profiles whose folder or file name matches no wheel, game or emulator, and the wheel a renamed folder belongs to. |
| One panel button does two things in a game | The game read the key before RocketLauncher's keymapper could block it: see [games that read the keyboard first](controller-input.md#games-that-read-the-keyboard-first). |
| A panel button freezes, fast-forwards or resets the game, saves or loads a state, or opens an emulator menu | An emulator hotkey is on a key the panel sends, often a player 2 direction or button: [where emulators keep their hotkeys](cabinet-architecture-reference.md#emulator-hotkeys-on-panel-keys). |
| RocketLauncher's Pause menu opens on one wheel but ignores the arrows and Enter | The menu suspends the emulator while it is open, and an emulator with its own low-level keyboard hook freezes with it and holds those keys back. Start the emulator without its hook (AppleWin: `-no-hook-system-key`), or have the module set `disableSuspendEmu := true` in `HaltEmu` and pause the emulator itself: [the Pause menu](cabinet-architecture-reference.md#pause-menu-bezels-and-cursors). |
| Future Pinball tables ignore coin, start and flippers | The table's script never started. `doctor` warns when the library is missing: [register it](#register-future-pinballs-type-library). |
| An emulator hotkey on Coin + another button does nothing from the panel | Coin may be the encoder's shift button, which changes what the other buttons send: [hotkeys and the shift button](controller-input.md#emulator-hotkeys-and-the-encoders-shift-button). |

[Light-gun setup and reversion](lightgun.md). Changing SpinDoctor tracking alone
does not remove hooks.

### Register Future Pinball's type library

Future Pinball's table scripts need the type library built into `Future Pinball.exe`
to be registered with Windows. A folder copied from another PC has no registration,
and the program doesn't add one when it runs as a normal user. Symptoms: tables load
and the camera keys (F1 to F8) work, but coin, start, flippers and the score displays
do nothing. Run this in PowerShell with Future Pinball closed, using your own path;
it registers the library for your Windows user only and needs no administrator rights.
0 means it worked. Run it again if Future Pinball moves.

```powershell
$exe = 'E:\Cabinet\Emulators\Future Pinball\Future Pinball.exe'
Add-Type -TypeDefinition @"
using System; using System.Runtime.InteropServices; using CT = System.Runtime.InteropServices.ComTypes;
public static class FpTypeLib {
    [DllImport("oleaut32.dll", CharSet = CharSet.Unicode)] static extern int LoadTypeLibEx(string file, int kind, out CT.ITypeLib lib);
    [DllImport("oleaut32.dll", CharSet = CharSet.Unicode)] static extern int RegisterTypeLibForUser(CT.ITypeLib lib, string path, string help);
    public static int Register(string exe) {
        CT.ITypeLib lib;
        int hr = LoadTypeLibEx(exe, 2, out lib);
        return hr != 0 ? hr : RegisterTypeLibForUser(lib, exe, null);
    }
}
"@
[FpTypeLib]::Register($exe)
```

### Amiga CD32 controls do nothing (WinUAE)

RocketLauncher's WinUAE module starts a CD32 or CDTV game with
`-f "<emulator>\Configurations\host\cd32host.uae"` (or `cdtvhost.uae`) and
`-s quickstart=cd32,0`. WinUAE 3.x reads that file before it lists the PC's
input devices and drops every custom input bind in it: the `joyport0=custom` /
`joyport1=custom` ports and their `input.4.*` lines, whether the device names in
them still match or not. Both game ports then fall back to their defaults, a
mouse in port 1 and keyboard layout A (the numeric keypad) in port 2, so the
panel, the stick and any pad do nothing. Loading the same file later from
WinUAE's own Configurations page keeps every bind, so it looks right while you
set it up.

- **Fix:** use WinUAE 4.x or later. 6.0.3 keeps the binds when it starts with
  `-f`, and saves them as `joyport0=custom0` with a `joyportcustom0=` line (the
  same for port 1). The module works unchanged: point `Emu_Path` at
  `winuae64.exe` in a new folder, with the Kickstart ROMs, `cd32.nvr` (the CD32's
  saves) and the `Configurations` folder copied over.
- **Check what WinUAE loaded:** in a game, open its settings window (F12) and
  save the configuration under a new name. `joyport0=custom0` and
  `joyportcustom0=` lines mean the binds are in; `joyport0=mouse` and
  `joyport1=kbd1` mean they were dropped.
- **Keep `winuae.ini`.** Started with `-portable`, WinUAE keeps its settings and
  the list of Kickstart ROMs it found in `winuae.ini` beside the program. Without
  it, every start scans the ROM folder and shows "Scanning ROM image files..."
  over the game.
- **Mouse games:** the module starts a game marked `UseMouse=true` in its system
  file (`Modules\WinUAE\<system>.ini`) with `host\cd32mousehost.uae` instead.
  If that file doesn't exist, the game starts on WinUAE's defaults with no binds.
  Create it, or set `UseMouse=false` so the game uses the pad config; CD32 games
  were made to work with the pad.
- **PS4 pads through DS4Windows:** WinUAE reads each DualShock 4 copy as a raw
  HID device named "Wireless Controller" and matches binds by its unique device
  name, so each pad keeps its own player. Its button numbers: 0 Square, 1 Cross,
  2 Circle, 3 Triangle, 4 L1, 5 R1, 6 L2, 7 R2, 8 Share, 9 Options. After the
  14 buttons come the axes as pairs of buttons: 14 to 17 are the left stick's
  left, right, up and down, and 26 to 29 the D-pad's.
- **"This software is for an NTSC system":** WinUAE's CD32 is a PAL console.
  Add `VideoMode=NTSC` under that game's section in the module's system file;
  the module then adds `-s ntsc=true` for that game only.

## LEDBlinky

| Symptom | Check / action |
|---|---|
| Search overlay crashes | `ledblinky check --menus Search,Genre,Favorites` finds LEDBlinky process hooks in a menu's `Settings.ini`; preview `ledblinky fix --menus …`, then `--apply`. An entry for the menu in `LEDBlinkyControls.xml` doesn't help: LEDBlinky never looks menus up there. |
| `doctor` warned "crash risk on: Genre, Favorites" | A false alarm from older versions, which wanted a `<game>` entry per menu in `LEDBlinkyControls.xml`. LEDBlinky reads only its `<emulator>` and `<frontEnd>` sections, and HyperSpin doesn't call it when these menus open. `<game name="Search" … spindoctor="compat-stub" />` lines an older `ledblinky fix` added are ignored; leave or delete them. |
| Unused game buttons animate | Inspect `[GameOptions] GamePlayLWAFile`, not just per-ROM colors. |
| Random frontend animation | Inspect `[FEOptions] FELWAFile`. |
| An animation you don't want keeps coming up at random | `<Random>` picks only files directly in LEDBlinky's `lwa` folder: move it into a subfolder (such as `lwa\archive`) to take it out of the rotation without deleting it. |
| LedBlinky Config says an animation has a missing or invalid signature | LEDBlinky plays it all the same. To add a signature, open it in the Animation Editor, then Animation → Save As. |
| Some animation buttons stay white | `LightFEControls=1` can override active frontend controls. |
| One board blinks constantly | Possible onboard flash speeds; the Restart Button Lights helper clears them (a live PAC-LED64 operation). `toolkit reset-button-lights` does only that, without restarting LEDBlinky. |
| Some buttons stay on one color while the rest of the panel animates | LEDBlinky looks for its boards only when it starts, so after a USB drop-out it can leave a board that came back on its last colors. Windows' System log shows the drop-out as the board's USB device arriving again (Kernel-PnP) while LEDBlinky ran. `toolkit restart-button-lights` (the Restart Button Lights helper) ends LEDBlinky, resets the flash speeds and starts it again, in about 5-10 s; restarting HyperSpin does the same. If it keeps happening, check the USB hub the boards hang off and its power supply. |
| Controls/colors wrong | Check emulator/ROM names, file schema and the physical input map; run audit/profiles/calibration as appropriate. |
| Games started from Favorites, Recently Played or Most Played light nothing | LEDBlinky looks a game up under the wheel it was started from, so these wheels need profiles of their own. Each `--apply` rebuild copies every game's profile from its own wheel when `ledblinky_dir` is set: `fav rebuild`, `recent rebuild`, `stats-report build-wheel`, the `spindoctor-fav` / `-recent` / `-stats` tools, the Refresh helpers and the GUI's auto-run task. SpinDoctor 3.10.0 and older did it from the main `spindoctor` commands only; rebuild the three wheels once after upgrading. |
| A wheel's buttons light in many different colors | Preview `ledblinky colors unify --color <name> --system "<wheel>"` (add `--game "<game>"` for one game), then `--apply`; GUI: LEDBlinky page → Colors → **One color**. Only colors change: no button is lit or darkened, and Black or `0,0,0` buttons stay dark. `--keep-admin` leaves Exit / Pause / Select. |
| A top-row button (a mouse click, Search) never lights | LEDBlinky lights the `LEDBlinkyInputMap.xml` port that lists one of a control's keys, so a port with no input codes lights for nothing; `admin-leds set --lmouse-on` (or **Left mouse** on the LEDBlinky page) says "Can't light". Give that port its key in LEDBlinky's Config Wizard (Input Map), e.g. `MOUSECODE_1_BUTTON1` for the left click. |
| Exit / Pause / Select stay dark in some games after `admin-leds set` | Those games' groups have no such control, and `set` only changes the ones there; add `--add-missing` (in the GUI, check **Also where a game has none**) or run `admin-leds add`. For one game only: `--system "<wheel>" --game "<game>"`, named as the wheel lists it. |
| A LEDBlinky change turned out wrong | `ledblinky undo` lists the copies made before each change; preview one with its ID (or `latest`), then `--apply`. GUI: LEDBlinky page → **Undo**. |
| Exit / Pause / Select light again in-game after `admin-leds randomize` | SpinDoctor 3.8.0 and older turned a button that `admin-leds set` had turned off back on when randomizing its color (`alwaysActive="1"` and its key put back), although the summary said "0 alwaysActive". `randomize` now changes colors only. Turn those buttons off again: `admin-leds set --select off` (or `--exit` / `--pause`) with the same `--emulator`, and `--game` for one game. |
| Coin/Start dark after remapping | Regenerate profiles with current AHK-remap handling and inspect effective keys. |
| A PC game or Flash wheel lights only Exit and Pause | Its emulator's keys can't be read, so `ledblinky profiles` lights the keys the game's AHK keymapper profile remaps or binds. RocketLauncher loads one file only, the first it finds: `Profiles\AHK\<wheel>\<game>.ahk` (the wheel's game name exactly), `<wheel>\<emulator>.ahk`, `<wheel>.ahk`, `_Default.ahk`. Check that the right one exists and that the wheel's `Keymapper_AHK_Method` is on. With the Internal method a plain hotkey on a menu navigation key (`w::Send {Up}`) never fires and stays dark; `*w::` works. |
| Dreamcast, Naomi or Atomiswave buttons on Flycast light wrong | `ledblinky profiles` reads Flycast's `mappings\SDL_Keyboard.cfg` (Dreamcast) and `SDL_Keyboard_arcade.cfg` (Naomi, Atomiswave); binds ending in `1` are player 2. A Naomi cartridge's own `SDL_Keyboard_<title>_arcade.cfg` is matched through the title in the ROM zip's header. Dreamcast games' own files (named after the disc's product number), GD-ROM, encrypted and Atomiswave sets' files can't be matched and use the general file; neither are driving games' pedals on the triggers lit. Light those by hand. |
| A wheel with a dot in its name (`Nokia N-Gage 2.0`, `Tiger Game.com`) lights nothing of its own | LEDBlinky cuts the wheel name at its last dot before it looks for a section (`NOKIA_N-GAGE_2`, `TIGER_GAME` in `UnknownGames.dat`), so a section named `Nokia_N-Gage_2.0` or `Tiger_Game.com` is never used. Game names keep their dots. `ledblinky check` and `doctor` ("Wheel sections") list such sections; rename `emuname` to the cut name, or run `ledblinky profiles --apply`, which renames it and keeps its groups. |
| PSP, PlayStation, PlayStation 2 or Vita buttons light wrong | `ledblinky profiles` reads the emulator's own keyboard binds from its portable folder: PPSSPP `memstick\PSP\SYSTEM\controls.ini` (`[ControlMapping]`, device `1-` is the keyboard, Android key codes), DuckStation `settings.ini` and PCSX2 2.x `inis\PCSX2.ini` (`[Pad1]` / `[Pad2]` lines `Cross = Keyboard/D`), Vita3K `portable\config.yml` or `config.yml` (`keyboard-button-cross: KeyD`). Key combinations, hotkeys (disc change, fast-forward) and per-game input profiles aren't read; an install that keeps its settings in Documents isn't found. |
| N-Gage, Xbox, Amiga or Jaguar buttons light wrong | `ledblinky profiles` reads EKA2L1's `bindings\<profile>.yml` (the profile `config.yml` names), Cxbx-R's keyboard input profiles in `settings.ini` (a port set to a pad lights the next keyboard profile), WinUAE's `Configurations\<game>.uae` or the wheel's host config (`Configurations\host\cd32host.uae` and the others RocketLauncher's module uses; `input.4.keyboard...` lines, `JOY2_` is player 1) and BigPEmu's `UserData\BigPEmuConfig.bigpcfg` (a `-localdata` install; one in AppData isn't found). Change the keys in the emulator, then run `ledblinky profiles` again. |
| Satellaview, N64, Mugen or MESS console buttons light wrong | `ledblinky profiles` reads SNESGT's `SNESGT.ini [key_config]`, Project64's `Config\NRage.ini` (the N-Rage input plugin only), each Mugen game's own `data\mugen.cfg` (beside the exe its `gamePath` in `Modules\MUGEN\MUGEN.ini` names, in its folder, `.zip` or `.7z`; a `Jump` other than 200 or 273 isn't understood), and a MESS driver's `cfg\<driver>.cfg`, Start, Select and keypad ports included. The first run over a Mugen wheel in `.7z` builds is slow (each archive is decompressed up to that file); later runs use the cache until an archive changes. |
| A MAME driving game's gas and brake stay dark | `Controls.ini` lists a game's buttons but never its pedals, so `ledblinky profiles` takes them from MAME: each pedal (`P1_PEDAL`, `P1_PEDAL2`, `P1_PEDAL3`) the game's own `cfg\<game>.cfg` names, lit on its increment key, or where it sets none, on the one `cfg\default.cfg` or the `ctrlr` file sets. MAME saves a pedal in a game's cfg only when something about it differs from the folder-wide setting, so a pedal the game leaves alone stays dark, and so does one whose increment is `NONE` or only MAME's own key (Left Ctrl, Left Alt, Space). Light those by hand. |
| LEDs/ServoStik start late | Inspect LEDBlinky startup log/config workload and duplicate startup, not only SpinDoctor. |
| The ServoStik is in the wrong mode for a game (a 4-way game on 8-way), or switches twice as it starts | LEDBlinky (`[JDR] UseServoStik=1` in its `Settings.ini`) and RocketLauncher (`[Ultimarc] ServoStik_Enabled` `4`, `8` or `auto` in `Global RocketLauncher.ini`, a wheel's own `RocketLauncher.ini` or a game's section in its `Game Options.ini`) both switch it, and the last one wins. Keep one. `doctor`'s **ServoStik** check warns and names it: RocketLauncher when it is on `auto` (the MAME module takes each game's ways from MAME itself) or LEDBlinky's controls data marks no game 2-way or 4-way, LEDBlinky when that data knows the 4-way games and RocketLauncher sets one mode for a whole wheel. Change `UseServoStik` with LEDBlinky and HyperSpin closed. RocketLauncher logs each switch ("told to go 4-Way") in `RocketLauncher.log`; `ServoStik_Exit_Mode` sets the stick again as a game exits. |
| `ledblinky prune` stops with "Cannot safely prune" | It changes nothing while a wheel's `<Wheel>.xml`, a list its `Genre.xml` names, or `Main Menu.xml` is missing or isn't a `<menu>` database, or while the Main Menu names a wheel with no `Databases` folder. Restore or repair the file it names. A Genre menu's `All Games` entry needs no file, and a wheel folder with no list of its own counts as a wheel with no games (prune names it in a warning), except for a wheel of MAME ROM names: restore its list, or save an empty `<menu></menu>` if it has no games yet. |

Pruned custom controls live in `.spindoctor/ledblinky_library`; preserve them.
Keep the oldest `controls.ini.*.bak` beside `Controls.ini` too:
`ledblinky profiles` reads LEDBlinky's community controls data from it
([LEDBlinky](cabinet-architecture-reference.md#ledblinky)).
Flash-check classifications are not a medical safety guarantee.

## After a drive, OS or emulator change

Run `doctor` and archive checks, then test a game directly and through RL.
Check internal emulator paths, not only `Rom_Path`.

- **Virtual discs:** correct DAEMON Tools path, drive letter and drive type.
- **ScummVM blank/quit:** game paths in `scummvm.ini` (`doctor` checks them); focus/fullscreen problems
  are separate from missing game data.
- **Dolphin fade timeout:** module must match installed Qt/wx generation and
  actual game title/class. Verify focus/fullscreen, not merely process existence.
- **Dolphin opens browser:** inspect effective command/ROM path.
- **RVZ archive rejected:** prefer bare RVZ; allow `rvz` in effective extensions.
- **“No CloseProcess section”:** inspect AHK file for accidental HTML/download
  page content; obtain the intended compatible module from a trusted source.
- **Controller edits revert:** RL may install custom per-game pad/Wii profiles.
- **Keyboard works only with gamepad on:** use explicit Dolphin keyboard device
  qualifiers alongside controller bindings.
- **Sideways Wii directions rotated:** turn the pad's D-pad as well as the panel's keys,
  in a profile only those games load: [sideways Wii games](nintendo-wii.md#turn-the-d-pad-keys-and-pad).
  A sideways game stuck in a pointer mode needs its
  [pointer hidden](nintendo-wii.md#games-that-switch-to-the-pointer).
- **Mapper still starts:** inspect RL Keymapper/User Functions, not just Windows startup.
- **Every launch slow:** check whether RL debug logging was left enabled.
- **A game is unpacked again at every start:** RL keeps only the last ones, and only
  while their size still matches: [unpacked games](xbox.md#unpacked-games). `doctor`'s
  "Games unpacked at start" lists the big ones, with the fix for each emulator. For a
  wheel that keeps its games unpacked, it warns when RL's own clean-up can still delete
  them: RL calls `7zCleanUp()` itself on a script error, and when a key interrupts the
  fade-in during an unpack. RL puts its settings before the module's code, so
  `sevenZGamesToKeep := ""` belongs above `StartModule()` in the module, and the wheel
  needs `7z_Delete_Temp=false`. On a `Skipchecks=Rom Extension` wheel it also warns when
  a kept game would start without its name: RL's `7z()` blanks it when it reuses a kept
  folder, so the module should start kept games straight from their folder.
- **Xbox games crawl:** one full CPU core and an idle GPU point to Cxbx-R's
  [core setting or build](xbox.md#one-cpu-core-is-full-and-the-game-crawls).
- **An Azahar setting doesn't take:** its `\default` line still says `true`, so Azahar
  ignores the value: [set both lines](nintendo-3ds.md#a-setting-that-doesnt-take).
- **A melonDS setting doesn't take, or a pause-menu save slot opens a file box:**
  melonDS writes `melonDS.toml` back when it closes, screen smoothing is now a
  per-window setting, and F9 opens a file box: [melonDS settings](nintendo-ds.md#settings),
  [save states](nintendo-ds.md#starting-games-from-rocketlauncher).
- **After moving from PCSX2 1.x to 2.x, the module, pad binds or save states don't
  carry over:** 2.x has no plugins and a new settings file; the BIOS and memory cards
  carry over, save states don't: [moving from PCSX2 1.x](playstation-2.md#moving-from-pcsx2-1x).
- **After moving Atari Jaguar games from Phoenix to BigPEmu, keys and save states don't
  carry over:** BigPEmu has its own settings file and needs no game library or BIOS;
  Phoenix's save states don't load: [moving from Phoenix](atari-jaguar.md#moving-from-phoenix).
- **After moving Dreamcast games from NullDC, Demul or Redream to Flycast, saves seem
  gone or a multi-disc game can't reach its next disc:** Flycast names each game's VMU by
  its product number, and changes discs only from its own menu: [moving to Flycast](sega-dreamcast-naomi.md#moving-from-nulldc-demul-and-redream),
  [multi-disc games](sega-dreamcast-naomi.md#multi-disc-games).
- **After moving 3DS games from Citra to Azahar, Mii heads show a red "no entry" sign:**
  Azahar 2127 ignores an old `00000000.app.romfs` system dump with no `00000000.app`
  beside it: [old Citra dumps](nintendo-3ds.md#old-citra-dumps-are-ignored).
- **After moving to a newer RetroArch, panel buttons slow the game or start netplay,
  a game-name popup shows at every start, the picture sits off-center, or saves
  seem gone:** the config came from the older version, and newer versions sort
  saves into core folders: [moving to a current RetroArch](cabinet-architecture-reference.md#moving-retroarch-wheels-to-a-current-retroarch).
  A hotkey the older version didn't have gets no line in its config, so the newer one
  gives it its factory key (slow motion on E, netplay on I). `doctor`'s **RetroArch
  cores and hotkeys** check reads the config each wheel starts with (`<System>.cfg`,
  else `<core>.cfg`, in the module's `ConfigFolder`, else `retroarch.cfg`) and lists
  hotkeys left on a key the panel sends: a letter or digit, or a key the LEDBlinky
  input map or the config's own player binds use.
- **MSU-1 (SNES CD) games black, or without their CD music, after a RetroArch
  upgrade:** current cores don't read `.bml` manifests, and bsnes shows these packs
  black: [MSU-1 packs](cabinet-architecture-reference.md#msu-1-snes-cd-packs).
- **A RetroArch core option doesn't take in some games:** a game's own `.opt` file is
  read instead of the core's, for every option, and written back when the game closes:
  [core options](cabinet-architecture-reference.md#moving-retroarch-wheels-to-a-current-retroarch).
- **A core option set in RetroArch's module INI (`Handy_Rotation`, `Nestopia_*`,
  `Mupen_*`) does nothing, or one an older copy had didn't move with the wheel:** a
  current RetroArch reads each core's own `.opt`, not `retroarch-core-options.cfg`:
  [module core options](cabinet-architecture-reference.md#rocketlaunchers-retroarch-module).
- **A migration stopped after moving HyperSpin, because it couldn't find Emulators,
  RocketLauncher or LEDBlinky any more:** older versions couldn't move folders that are inside the
  HyperSpin folder. Run `migrate --undo latest`, check the folders in Setup, and migrate
  again with a current release.
- **Restoring to new drive letters:** preview `backup restore --use-current-paths`.
- **A drive letter changed, or you moved the library yourself:** preview
  `fix-paths --from D: --to E:`, or the two folders
  ([Migration](workflows.md#migration)).
- **A folder ending in `.before-restore` is beside one of your folders:** a restore was
  cut off, and your files from before it are in there. Restore that part again with
  `--overwrite`: [backup and restore](workflows.md#backup--restore).

SpinDoctor cannot universally rewrite third-party emulator internals.
See [cabinet reference](cabinet-architecture-reference.md) and
[migration](workflows.md#migration).

## Reporting a problem

Include version, OS, exact command and a short reviewed error excerpt.
Do not attach complete configuration, unreviewed test screenshots or backups.
[Privacy checklist](privacy.md).
