# Windows binaries

No Python installation is needed. Get a zip from the
[latest release](https://github.com/phillram/spindoctor/releases/latest):

| Edition | Windows 10/11 | Windows 7 SP1/8/8.1 | Contents |
|---|---|---|---|
| GUI | `spindoctor-gui-win10.zip` | `spindoctor-gui-win7.zip` | `spindoctor.exe` |
| CLI | `spindoctor-cli-win10.zip` | `spindoctor-cli-win7.zip` | `spindoctor-cli.exe` |

Each EXE embeds all workers and deployment media and works alone. Separate
Favorites/Recent/Stats EXEs are no longer shipped. The Win7 build uses Python
3.8.10/PyInstaller 5.13.2; the modern build uses Python 3.12/PyInstaller 6.x
(bootloader minimum Windows 8.1). Use the Win7 download on Windows 8.
Windows 7 RTM, XP and Vista are unsupported.

Application compatibility does not imply OS security support. See the
[legacy OS guide](windows-10-migration.md). The Win7 build has to use older
libraries, for pictures and downloads among others, with known security problems
that won't be fixed for it. Use the Win10 download wherever it runs.

## Install and first run

1. Compare the zip's SHA-256 with `SHA256SUMS.txt` from the release.
   PowerShell: `Get-FileHash .\spindoctor-gui-win10.zip -Algorithm SHA256`.
2. Extract the EXE to a stable folder, such as `C:\SpinDoctor`.
3. Open **`spindoctor.exe`**, save cabinet paths in **Setup**, then run Diagnostics.

For CLI use, open a terminal first:

```text
C:\SpinDoctor\spindoctor-cli.exe --version
C:\SpinDoctor\spindoctor-cli.exe config init
C:\SpinDoctor\spindoctor-cli.exe doctor
```

You may add the folder to your user PATH through Windows Environment Variables.
Do not replace PATH with a copied `setx` command. Examples elsewhere use the
pip name `spindoctor`; substitute `spindoctor-cli`.

## GUI launcher

See the [page guide and screenshots](gui.md). The GUI relaunches itself with
`--run-tool` for workers. One-file builds extract to a temporary runtime folder;
do not remove that folder while they run. The wheel logos, music, and videos stay
inside the EXE until one is installed, so they don't slow down each start.

## Wiring into HyperSpin

Use [install-tools](standalone-tools.md) to generate `.bat` helpers pointing at
your EXE. Embedded wheel workers can also be called directly:

```text
spindoctor-cli.exe --run-tool spindoctor-fav rebuild --apply
```

For a windowed GUI EXE in a `.bat`, use `start "" /B /WAIT` to wait for completion.

## Updating

Close SpinDoctor and its workers, replace the EXE, then reopen it. Settings live
in `%USERPROFILE%\.spindoctor`, not beside the program.

After moving or renaming the EXE, open it once: cabinet tools whose EXE is gone
then run it from there ([how](standalone-tools.md)). Tools installed by 3.12.0 or
older name one EXE only, so install them once more with the same selections;
`doctor` flags the ones that need it. After upgrading from v2, also re-enable
startup wheel refresh, and reinstall intro autorun if used.
Opening the GUI points the wheel refresh and intro autorun tasks at itself when
the EXE they ran is gone, as after the 3.4.0 rename of `spindoctor-gui.exe`.

## Troubleshooting

- **CLI flashes and closes:** run `spindoctor-cli.exe` in a terminal.
  `spindoctor.exe` is the GUI; older releases used different names.
- **SmartScreen/antivirus:** releases are unsigned. Verify origin/checksum;
  do not disable protection globally or restore an unverified binary.
- **Missing `api-ms-win-core-path` on Win7:** use the Win7 download and SP1.
- **Workers fail:** inspect Output, check extraction-directory permissions and
  quarantine history. Re-extract the correct release before reporting.

For packaging and isolated EXE validation, see [build instructions](../build/README.md).
