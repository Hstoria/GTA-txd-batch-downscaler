# TXD Batch Downscaler

Batch-downscale GTA texture dictionaries (`.txd`) from a folder or straight inside an `.img` archive. Rebuild or trim mipmaps, fix odd texture sizes, and import the results back into an archive. Comes with a desktop GUI and a command line interface.

> **Status:** the TXD engine, the IMG writer and the GUI logic are covered by automated tests, but those tests use synthetic files. The tool has not been verified against every real game archive. **Always work on copies and keep backups.** See [Safety](#safety-and-backups) and [Known limitations](#known-limitations).

## Contents

- [Features](#features)
- [Supported formats](#supported-formats)
- [Quick start (Windows)](#quick-start-windows)
- [Run from source](#run-from-source)
- [Using the GUI](#using-the-gui)
- [Using the command line](#using-the-command-line)
- [Working with .img archives](#working-with-img-archives)
- [Per-file rules and skip patterns](#per-file-rules-and-skip-patterns)
- [Safety and backups](#safety-and-backups)
- [Build the executable](#build-the-executable)
- [Troubleshooting](#troubleshooting)
- [Known limitations](#known-limitations)
- [Changelog](#changelog)
- [Contributing](#contributing)
- [License and disclaimer](#license-and-disclaimer)

## Features

**Resizing**
- Divide by 2×, 3×, 4× or any factor you type (1.5, 5, …), limit the longest side, or set a fixed size.
- Power-of-two rounding (nearest, down, up or off) and a minimum texture size.
- Optional fix for textures whose sides are not powers of two.
- Textures are never enlarged unless you explicitly allow it.
- Match original sizes: resize every texture to the size it has in the original game files (a folder or an `.img`), so all sizes match exactly.

**Mipmaps**
- Keep, generate (full chain) or remove mipmaps.
- Smallest mip level: skip or trim the tiny 2×2 and 1×1 levels.
- Gamma-correct mip generation, and alpha-aware averaging so transparent textures do not get dark or coloured edges.
- Optional trilinear filtering flag on mipmapped textures.

**Quality**
- Resampling filters: Lanczos, bicubic, bilinear, box, nearest.
- Optional sharpening after resizing.
- Built-in DXT1/DXT3/DXT5 encoder with fast, balanced and high quality levels.
- Every rebuilt texture and every rebuilt dictionary is checked before it is written. A texture that fails the check is left as it was.

**Batch work**
- Folders (optionally with subfolders), single `.txd` files, and `.img` archives.
- Per-file rules (`vehicle*.txd=2x; player.txd=keep; *=512px`), skip patterns for files and textures (optionally limited to one file with `file.txd:texture`), and a "leave small textures alone" threshold.
- Dry run that reports the result without writing anything.
- Multi-process, with the worker count chosen automatically. Workers run at reduced priority so the PC stays responsive.
- CSV report of every texture, and `.bak` backups with a one-click restore.

**Archives**
- Reads and writes `.img` archives: the single-file format (`VER2`) and the older `.img` + `.dir` pair (`VER1`).
- Keeps every entry at its original position by default.
- Imports files from a folder into an archive, replacing entries with the same name and adding new ones.

**GUI**
- Presets (built-in and your own), settings that persist between runs, keyboard shortcuts, and a texture inspector with a before/after preview of the real result.
- Select textures in the inspector and keep them unchanged with one click.
- A Stop button that reacts within a second, a progress bar based on data size, and a settings panel that scrolls on small screens.
- After every run the log lists the files that were left unchanged and why.

## Supported formats

| Supported | Not supported (skipped with a note in the log) |
| --- | --- |
| PC textures (Direct3D 8 and Direct3D 9 platforms) | PS2, Xbox and mobile textures |
| DXT1, DXT3, DXT5 | 4-bit palettes |
| 32-bit (with or without alpha) | Cube maps |
| 16-bit 5-6-5, 1-5-5-5 and 4-4-4-4 | |
| 8-bit palettised and 8-bit greyscale | |

A texture that is not supported is left unchanged. The rest of the file is still processed.

## Quick start (Windows)

1. Open the **Releases** page of this repository and download `TXD Batch Resizer.exe`.
2. Double-click it. Windows SmartScreen may warn about an unknown publisher because the file is not code-signed. Choose **More info**, then **Run anyway**.
3. Pick an input, choose a resolution, and press **Start processing**.

No installation is needed. If there is no release yet, [build the executable yourself](#build-the-executable) or [run from source](#run-from-source).

## Run from source

You need **Python 3.10 or newer** (developed and tested on 3.13). The GUI uses tkinter, which is included in the standard Windows and macOS installers from python.org.

1. **Get the code.**
   ```bash
   git clone https://github.com/<your-username>/txd-batch-resizer.git
   cd txd-batch-resizer
   ```
   Or download the repository as a ZIP and extract it.
2. **Create a virtual environment** (recommended).
   ```bash
   python -m venv .venv
   ```
   Activate it:
   - Windows PowerShell: `.venv\Scripts\Activate.ps1`
   - Windows cmd: `.venv\Scripts\activate.bat`
   - Linux and macOS: `source .venv/bin/activate`

   If PowerShell refuses to run the script, run `Set-ExecutionPolicy -Scope Process Bypass` first.
3. **Install the dependencies.**
   ```bash
   pip install -r requirements.txt
   ```
4. **Start the GUI.**
   ```bash
   python txd_resizer.py
   ```
   Any argument switches to the command line instead, see [Using the command line](#using-the-command-line).

**Using VS Code:** open the folder, press `Ctrl+Shift+P`, run **Python: Select Interpreter** and choose the `.venv` one, then open the integrated terminal (`` Ctrl+` ``) and run the commands above. Linux users may need `sudo apt install python3-tk` for the GUI.

## Using the GUI

Start the program without arguments, or double-click the executable. You can also drag a folder, an `.img` file or a `.txd` file onto the executable.

1. **Choose the input.** Click **Folder** for a folder of `.txd` files, or **File** for an `.img` archive or a single `.txd`. The output folder is filled in automatically as `<input>_resized`.
2. **Pick the settings** in the tabs below the folders:
   - **Resolution:** 2×, 3×, 4×, Factor (type any value, such as 1.5 or 5) or Custom (divide by a factor, limit the longest side, or fixed size). Also the size rounding mode and the minimum size.
   - **Mipmaps:** keep, generate or remove; trilinear flag; smallest mip level; gamma-correct generation.
   - **Filters:** per-file rules, skip files, skip textures, and the small-texture threshold.
   - **Advanced:** resampling filter, sharpening, compression quality, parallel workers, and the fix for non-power-of-two sizes.
   - **IMG:** import into an archive, and the option to shrink the archive file.
3. **Optional: use a preset.** The preset box in the header applies a group of settings in one click. **Save** stores your own, **Delete** removes it.
4. **Check before you commit.** Press **Dry run** (F5) to see what would change without writing anything. The **Textures** tab shows the textures of the selected file and a before/after preview of the result with the current settings.
5. **Press Start processing** (Ctrl+Enter). Progress, the time left and a per-file log appear on the right. **Stop** (Esc) cancels after the files in progress.
6. **Review the result.** The summary cards show files processed, textures modified and space saved. **Export CSV** saves a per-texture report. **Open output folder** jumps to the results.

| Shortcut | Action |
| --- | --- |
| Ctrl+Enter | Start processing |
| F5 | Dry run |
| Ctrl+O | Choose an input folder |
| Esc | Stop |

**Overwrite the originals.** Tick this to modify files (or the `.img`) in place. With **Keep a .bak backup** ticked, each original is saved next to the new file first. **Restore backups** puts them back.

## Using the command line

```text
python txd_resizer.py INPUT [options]
```

`INPUT` is a folder, a single `.txd`, or an `.img` archive. Run `python txd_resizer.py --help` for every option.

| Task | Command |
| --- | --- |
| Halve every texture in a folder | `python txd_resizer.py "C:\models\txd" -s 2` |
| Include subfolders | `python txd_resizer.py "C:\models" -r -s 2` |
| Cap the longest side at 512 px | `python txd_resizer.py "C:\models\txd" -m 512` |
| Fixed size | `python txd_resizer.py "C:\models\txd" --size 256x256` |
| Generate full mipmaps | `python txd_resizer.py "C:\models\txd" -s 2 --mipmaps add` |
| Trim mip levels below 8 px | `python txd_resizer.py "C:\models\txd" -m 16384 --mip-min 8` |
| Gamma-correct mips and light sharpening | `python txd_resizer.py "C:\models\txd" -s 2 --mipmaps add --mip-gamma --sharpen light` |
| Fix odd sizes only | `python txd_resizer.py "C:\models\txd" -m 16384 --fix-npot` |
| See what would happen | `python txd_resizer.py "C:\models\txd" -s 2 --dry-run` |
| Write a per-texture CSV report | `python txd_resizer.py "C:\models\txd" -s 2 --report report.csv` |
| Overwrite in place (keeps `.bak`) | `python txd_resizer.py "C:\models\txd" --inplace -s 2` |
| Restore the backups | `python txd_resizer.py "C:\models\txd" --restore` |
| Skip files and textures | `python txd_resizer.py "C:\models\txd" -s 2 --skip-files "hud.txd,fonts*.txd" --skip-textures "*plate*"` |
| Match the sizes of the original game files | `python txd_resizer.py "C:\mod\txd" --match-sizes "C:\GTA San Andreas\models\gta3.img"` |
| Different settings per file | `python txd_resizer.py "C:\models\txd" --rules "vehicle*.txd=2x;player.txd=keep;*=512px"` |

By default the output goes to `<input>_resized`. Use `-o FOLDER` to choose another folder. The exit code is `0` on success, `1` if any file failed and `2` for invalid arguments or input.

The windowed executable has no console, so command line output is only visible when you run the Python script (or a build made with `--console`).

## Working with .img archives

### Downscale an archive

```bash
python txd_resizer.py "C:\Game\models\gta_int.img" -o "C:\temp\out" -s 2
```

Copy the resulting `.img` back into the game folder after testing it.

**By default every entry keeps its original position.** The header, the directory and all entries that are not TXD files stay byte-for-byte identical, and each rebuilt TXD is written into its original slot. The file size on disk therefore stays the same. The textures inside are smaller, which is what matters for memory use. A TXD that ends up larger than its slot (for example when mipmaps are added to many small textures) is moved to the end of the archive and only its directory entry changes.

**`--compact`** (GUI: *Shrink the IMG file*) rebuilds the archive tightly, which makes the file smaller but changes the position of every entry. Use it only if you need the smaller file and have tested the result in the game.

For `.img` + `.dir` archives (older games) the `.dir` file next to the `.img` is detected and updated automatically.

### Overwrite an archive

```bash
python txd_resizer.py "C:\Game\models\gta_int.img" --inplace -s 2
```

The original is kept as `gta_int.img.bak` (and `.dir.bak` when the directory changed). `--restore` on the folder brings it back. If nothing would change, the archive is not touched at all. You need free disk space of roughly the archive size, because the new archive is written to a temporary file first.

### Import files into an archive

Replace entries of an archive with the files from a folder, and add the files that are not in it yet:

```bash
python txd_resizer.py "C:\my_txd_folder" --import-into "C:\Game\models\gta_int.img" -o "C:\temp\out" -s 2
```

- Files are matched to entries by name, ignoring case.
- TXD files are downscaled with the current settings first. Add `--no-convert` to import every file exactly as it is.
- `--no-add` only replaces existing entries.
- `--inplace` overwrites the archive (with a `.bak` backup).
- Names longer than 23 characters cannot be stored in an IMG and are skipped. Files ending in `.bak` or `.tmp` are ignored.
- If a file fails to convert, the existing entry stays as it was.
- If the directory of a `VER2` archive has no room for the new entries, the first entries are moved to the end of the archive to make space.

### Inspect an archive

```bash
python txd_resizer.py "C:\Game\models\gta_int.img" --img-info
```

Prints the format, the number of entries, whether the directory order matches the storage order, gaps between entries, the size fields, and the first few entries. Useful when reporting a problem.

## Per-file rules and skip patterns

**Rules** apply different settings to different files. Syntax: `pattern=value`, separated by `;` or new lines. The first matching rule wins and files that match no rule use the normal settings.

| Value | Meaning |
| --- | --- |
| `2x`, `1.5x` | Divide by this factor |
| `512` or `512px` | Limit the longest side |
| `keep` | Leave the file untouched |

Example: `vehicle*.txd=2x; player.txd=keep; *=512px`. Patterns are case-insensitive and support `*` and `?`.

**Match original sizes** resizes every texture to exactly the size it has in the original game files. Point it at the original models folder or at an `.img` (for example `gta3.img`); files and textures are matched by name, ignoring case. Textures whose original size is larger than the current one are left alone, and textures that are not in the original files use your normal settings (or stay unchanged if you tick the option for that, `--unmatched keep` on the command line).

**Skip files** leaves matching files untouched (they are still copied to the output). **Skip textures** leaves matching textures untouched inside the files that are processed. Both take comma-separated patterns such as `hud.txd, fonts*.txd` or `*plate*`. To protect a texture in one file only, write `file.txd:texture`, for example `vehicle.txd:*plate*`. In the **Textures** view you can also select textures and press **Keep selected unchanged** (tick **This file only** to scope it to the open file); they are added to the Skip textures list for you.

## Safety and backups

- Work on **copies** of your game files, or keep a clean backup. Never test on your only copy.
- By default nothing is overwritten: results go to a new folder.
- With **Overwrite**, originals are kept as `.bak` files unless you turn that off.
- Writes go to a temporary file first and replace the target only when everything has succeeded. Cancelling leaves no partial files behind.
- A dry run (`F5` or `--dry-run`) writes nothing.
- Every rebuilt texture and dictionary is verified. A texture that fails verification stays as it was.
- Do not commit game files to a public repository. The `.gitignore` in this repository excludes `.img`, `.dir` and `.txd` files for that reason.

## Build the executable

You need Windows and Python 3.12 or 3.13. PyInstaller may not support the very newest Python releases yet.

**One click:** double-click `build_exe.bat`. It creates a virtual environment, installs the dependencies and PyInstaller, and builds `dist\TXD Batch Resizer.exe`.

**Manually:**

```bash
pip install -r requirements.txt pyinstaller
python build_exe.py
```

| Option | Effect |
| --- | --- |
| `--onedir` | Build a folder instead of a single file (starts faster) |
| `--console` | Keep a console window (useful for debugging) |
| `--dry-run` | Only create the icon and print the build command |
| `--script PATH` | Use a differently named script |

`build_exe.py` finds `txd_resizer.py` (or `resizer.py`) next to itself and generates the icon automatically.

**With GitHub Actions:** the workflow in `.github/workflows/build.yml` builds the executable on a Windows runner. Run it from the **Actions** tab, or push a tag such as `v1.6.0` to also publish the file on the Releases page. See `PUBLISHING.md` for details.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `No module named 'numpy'` or `'PIL'` | Activate the virtual environment and run `pip install -r requirements.txt`. |
| `No module named 'tkinter'` (Linux) | Install it: `sudo apt install python3-tk`. The command line works without it. |
| Windows SmartScreen or an antivirus flags the `.exe` | The executable is not code-signed, and PyInstaller executables are sometimes flagged by mistake. Build it yourself from the source if you prefer. |
| The window is cut off on a scaled display | The window size follows the content and the screen. If something is clipped, please open an issue with a screenshot and your display scale. |
| PyInstaller fails | Use Python 3.12 or 3.13 in a fresh virtual environment. |
| The game crashes after using a processed archive | Test with a clean copy of the original archive, default settings and an output folder (no overwrite). Try `--rules "*=keep"` to rebuild the archive without changing any texture, then narrow the problem down with rules such as `vehicle*.txd=2x;*=keep`. Run `--img-info` on the original and the result and include the output in your report. |
| Textures look soft | Use sharpening (Light or Medium), a smaller reduction, or the Lanczos filter. |
| Distant textures look too dark or too bright | Toggle gamma-correct mip generation. |

## Known limitations

- Only PC (Direct3D 8 and 9) textures are processed. PS2, Xbox and mobile textures, 4-bit palettes and cube maps are skipped.
- The test suite uses synthetic archives and textures. Real game archives may contain cases that are not covered. Please report any problem together with the output of `--img-info`.
- Converting 32-bit textures to DXT is not implemented.
- The GUI is built with tkinter and is tuned for Windows. It is expected to work on Linux and macOS but is less tested there.
- A rebuilt archive keeps its original size on disk unless `--compact` is used.

## Changelog

- **1.6.0**: Match original sizes (resize to the sizes in the original game files).
- **1.5.0**: Keep selected textures unchanged from the inspector; `file.txd:texture` skip patterns.
- **1.4.x**: Scrollable settings panel and compact folder section; progress by data size with elapsed time and a better estimate.
- **1.3.x**: Stop reacts immediately; Factor mode (any divisor such as 1.5 or 5); report of files and textures that were left unchanged; greyscale 8-bit textures.
- **1.2.0 and earlier**: layout-preserving `.img` writer, importing into archives, mipmap floor and gamma-correct mips, VER1 archives.

## Contributing

Bug reports and pull requests are welcome. When reporting a problem, please include:

- the game and the archive or file involved,
- the exact settings or command line you used,
- the log output, and for archives the output of `--img-info`.

Keep the code style consistent with the existing file: no comments, small functions, and clear error messages.

## License and disclaimer

Released under the [MIT License](LICENSE).

This is an unofficial community tool. It is not affiliated with, endorsed by or connected to Rockstar Games or Take-Two Interactive. Grand Theft Auto is a trademark of Take-Two Interactive Software, Inc. This repository contains no game files and you must own the game to use the tool with its files.
