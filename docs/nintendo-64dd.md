# Nintendo 64DD disks in Project64

SpinDoctor doesn't install emulators or supply games, BIOS or disk images. These notes are
about running original Nintendo 64DD disk images (`.ndd`) from RocketLauncher. Checked on
Windows 10 with LuigiBlood's 64DD build of Project64 2.4 (`2.4.0.1778-g28741a0`, built
December 2017, from 64DD.org) and RetroArch 1.22.2: check again after an upgrade, on a copy
first.

Most 64DD wheels run cartridge conversions: each disk game patched into an N64 cartridge
image, which any N64 emulator starts. RocketLauncher's `Project64 (v2.x).ahk` module says in
its notes that only disk-to-cartridge conversions work and that original disk images aren't
supported. That was true of the Project64 builds of its day. LuigiBlood's build runs the
original disks with the same module, once it has the 64DD BIOS. A disk keeps its saves the
way the real drive does, which some conversions can't.

## What you need

- **The emulator:** LuigiBlood's 64DD build of Project64 2.4. Its title bar shows
  `Project64 2.4.0.1778-g28741a0-dirty`, and its `INFO.txt` says it was built on 2017/12/03. Only
  this build was tried here; keep it in its own folder, beside any other Project64 the N64
  wheel uses.
- **The 64DD BIOS (IPL):** the Japanese retail IPL, dumped from your own 64DD. It's often
  named `64DD_IPL.bin`. Put it beside `Project64.exe`.
- **Disk images:** `.ndd` dumps of your own disks, about 65 MB each.

## The 64DD BIOS (IPL)

Project64 keeps its settings in `Config\Project64.cfg` beside the exe. Name the IPL there,
under `[default]`, with its full path:

```ini
[default]
Disk IPL ROM Path=D:\Arcade\Emulators\Project64 64DD\64DD_IPL.bin
```

- **The section is `[default]`,** where Project64 keeps its other general settings
  (`Auto Full Screen`, which RocketLauncher's module sets, is there too). The same line
  under `[Settings]` isn't read.
- **Without the line,** a disk image makes Project64 open a file box that asks for the 64DD
  IPL. Started from RocketLauncher, nobody answers it from a panel, and the launch hangs.
- **Project64 writes the whole file back when it closes,** so edit it only while Project64 is
  closed, and back it up first.

## Starting disks from RocketLauncher

The stock `Project64 (v2.x).ahk` module starts a disk the same way as a cartridge; nothing in
it needs to change. In the emulator's section (`Settings\Global Emulators.ini`, or the wheel's
own `Emulators.ini`), add `ndd` to `Rom_Extension`:

```ini
[Project64 64DD]
Emu_Path=..\Emulators\Project64 64DD\Project64.exe
Rom_Extension=ndd|7z|zip|n64|z64|v64
Module=..\Project64\Project64 (v2.x).ahk
```

- **A wheel can mix disks and cartridge conversions.** Each game starts from whichever file
  has its name. List `ndd` first, so a disk wins over an unpacked conversion (`.n64`, `.z64`,
  `.v64`) of the same name.
- **Don't keep a conversion archive with the same name as a disk** in `Rom_Path`. With
  `7z_Enabled=true` RocketLauncher tries the archive extensions before `Rom_Extension`, so the
  `.zip` would still start. Move it out, or give the disk the game's name and the archive
  another.
- The original disks are Japanese. A wheel whose conversions are fan translations (F-Zero X
  Expansion Kit, Mario Artist Paint Studio) loses the translation with the original disk;
  keep those conversions.

## Keep disks unzipped

Project64 doesn't write to the `.ndd`. The first time a game starts, it makes
`<disk name>.ndr` beside the disk: a full copy of the disk (about 65 MB), and the game's saves
go into it.

- **Don't zip or 7z the disks.** RocketLauncher unpacks an archived disk into its
  `7z_Extract_Path`, so the `.ndr` is made there, and RocketLauncher deletes it with the
  unpacked game when the game closes (`7z_Delete_Temp=true`, or all but the newest
  `7z_Games_to_Keep`): the save is gone. Keep each `.ndd` unpacked in `Rom_Path`.
- **Keep the `.ndr` files.** They look like spare copies of the disks, but they hold the
  saves: don't remove them as duplicates or files no game uses, and back them up with the
  disks.

## GLideN64 sees every disk as the IPL

The build draws with GLideN64 (`Plugin\GFX\GLideN64.dll`; Project64's `Config\Project64.cfg`
names it `GLideN64 rev.41b0bffe`). GLideN64 takes per-game settings from
`Plugin\GFX\GLideN64.custom.ini`, one section per game, found by the game's name (a few by a
checksum). A disk game starts from the 64DD IPL, so to this GLideN64 every disk is the same game, `64DD IPL (JPN)`,
and a section with that name applies to every disk game.

- **Remove a `[64DD%20IPL%20(JPN)]` section** from `GLideN64.custom.ini`, with Project64
  closed and the file backed up. The one found on a real cabinet turned on N64 depth compare,
  native resolution and frame-buffer copies to and from RDRAM:

  ```ini
  [64DD%20IPL%20(JPN)]
  Good_Name=64DD IPL (JPN)
  frameBufferEmulation\N64DepthCompare=1
  frameBufferEmulation\copyToRDRAM=1
  frameBufferEmulation\copyAuxToRDRAM=1
  frameBufferEmulation\copyFromRDRAM=1
  frameBufferEmulation\copyDepthToRDRAM=2
  frameBufferEmulation\nativeResFactor=1
  ```

  It drew dotted lines over shapes and jagged edges in every disk game, while their cartridge
  conversions, which GLideN64 knows by their own names, looked right. Without it, the disks
  are drawn with the same settings as the conversions.
- **Don't add a section for one disk game:** it would apply to all of them.

## Games that need more than their disk

RocketLauncher starts one file per game, and a few disks need a second disk or a cartridge
with them. For these, the cartridge conversion is the practical choice:

| Game | Its disk |
|---|---|
| F-Zero X Expansion Kit | Needs the Japanese F-Zero X cartridge loaded with it. |
| Kyojin no Doshin - Kaihou Sensen Chibikko Chikko Daishuugou (Doshin the Giant 2) | Asks for the first Doshin the Giant disk. |
| Dezaemon DD | An expansion disk (a prototype); it fails on its own. |

Keep the conversion, too, for a game whose only disk dump is marked `[b]` (bad dump), even
if the disk reaches its title screen.

## RetroArch can't start a disk alone

RetroArch's mupen64plus_next core (the build that comes with RetroArch 1.22.2) can't start a
disk-only game:

- Its "N64 Disk Drive" subsystem takes a cartridge as its second file, so a disk can't be
  loaded on its own that way.
- A bare `.ndd` given as the game is refused: RetroArch's log says
  `mupen64plus: failed to load ROM`, then `Failed to load content`.

Upstream pull request
[libretro/mupen64plus-libretro-nx#646](https://github.com/libretro/mupen64plus-libretro-nx/pull/646)
would let the core start a bare disk. Until a release has it, use Project64 as above.

## Panel and pads

The 64DD build comes with the N-Rage input plugin (`Config\NRage.ini`), set up as for any
Project64. A controller set to read only an Xbox-type pad (`xInput=1`) ignores the keyboard,
so the panel does nothing: [controller guide](controller-input.md).
