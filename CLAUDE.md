# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

M4B to MP3 Batch Converter — a Windows desktop GUI app that batch-converts DRM-free `.m4b` audiobook files to MP3 using ffmpeg. Built with Python/Tkinter. Requires **Python 3.11+**.

## Commands

```powershell
# Run from source (no console window — recommended)
pythonw inaudible_batch.py

# Run from source (with console window — for debugging)
python inaudible_batch.py

# Install PyInstaller (CI pins 6.22.3)
pip install pyinstaller==6.22.3

# Build standalone .exe with PyInstaller
pyinstaller --onefile --windowed --name inaudible_batch --version-file version.txt inaudible_batch.py

# Install desktop shortcut
python install_shortcut.py
```

## Architecture

The project is split across three Python files (no tests, linters, or type-checking configuration exist):

- **`inaudible_batch.py`** — Tkinter GUI entry point and application class; delegates conversion logic to `m4b_core`; settings-path, geometry and duration-format helpers stay here.
- **`m4b_core.py`** — Tk-free core logic (imports only `os`, `sys`, `json`, `subprocess`), importable on headless machines: file discovery, filename sanitization/clamping, ffprobe/ffmpeg metadata parsing, output path building, unique naming, DRM heuristic, ffmpeg command construction, progress parsing, and batch outcome classification.
- **`install_shortcut.py`** — standalone Desktop shortcut installer using Windows Script Host (`cscript` with a temporary `.vbs` file); imports neither of the other two modules.

### Key structural sections

**`inaudible_batch.py`**:

1. Module docstring + imports
2. **`ConverterApp(tk.Tk)`**
   - `__init__`: state variables, defaults, UI setup
   - `_build_ui`: directory, ffmpeg/ffprobe paths, audio settings (bitrate, sample rate, channels, normalize, chapters, naming, threads), scan/select/clear buttons, scrollable file checklist, progress bar + mode toggle, status/percent labels, color-coded main log, Start/Stop/Clear Log/Logs…/Quit controls
   - Event handlers and batch orchestration: scan/start/stop/close controls, `_worker`, `_convert_all`
   - `_run_ffmpeg_with_progress`: streams ffmpeg output to the detail log, emits progress, handles stop/DRM/error and partial-file cleanup
   - `_extract_cover`: best-effort cover JPEG extraction
   - `_poll_queue` and `_log_append`
3. **`ToolTip`** class: hover tooltip helper
4. Entry point `main()`

**`m4b_core.py`**:

1. Defaults and constants: `APP_VERSION`, `FFMPEG_EXE_DEFAULT`, `FFPROBE_EXE_DEFAULT`, `_KNOWN_TAG_KEYS`, `_MP3_SAMPLE_RATES`
2. Core helpers: `format_file_size`, `find_m4b_files`, `sanitize_filename`, `clamp_filename_base`, `parse_ffprobe_json`, `parse_ffmpeg_tag_lines`, `run_tracked`, `probe_metadata_and_chapters`, `build_output_paths`, `unique_path`, `is_likely_protected`
3. `build_ffmpeg_cmd`
4. `parse_ffmpeg_time`
5. `classify_batch_outcome`

**`install_shortcut.py`**:

1. `SHORTCUT_NAME`
2. Helpers: `_escape_vbs_string`, `_get_desktop` (registry lookup with fallback), `_find_pythonw`
3. `create_shortcut`: checks that `inaudible_batch.py` and `m4b_core.py` are present, writes a temporary `.vbs`, runs `cscript //Nologo`, verifies the `.lnk` was created, and cleans up the temp file
4. Entry point

### Threading model

- Conversion runs in a **daemon thread** (`_worker`, `inaudible_batch.py`)
- Progress is reported back to the main thread via a **`queue.Queue`**
- Main thread polls the queue with `_poll_queue` (calls `.after(100, ...)` to reschedule, or `.after(10, ...)` while a backlog drains)
- Stop support: terminates the running ffmpeg or probe process and deletes partial output
- Directory scans run in their own daemon thread and return through the same queue (`scan_done`)
- ffmpeg writes `<name>.mp3.part`; it is renamed to `.mp3` only after a verified finish

### Metadata probing

- `probe_metadata_and_chapters` uses **ffprobe** JSON output (`parse_ffprobe_json`) to read tags, duration, chapters, and source bitrate (rounded to the nearest standard CBR step)
- Falls back to **ffmpeg stderr scraping** (`parse_ffmpeg_tag_lines`) when ffprobe is unavailable or fails; only tags in `_KNOWN_TAG_KEYS` are scraped, stopping at the stream/chapter section
- Malformed, zero-length or past-end chapters are skipped individually and returned as warnings, as are probe failures
- `_start` in `inaudible_batch.py` checks that ffmpeg exists and prompts if ffprobe is missing

### ffmpeg command building

`build_ffmpeg_cmd` constructs the ffmpeg command line with:

- MP3/LAME codec (fixed)
- Configurable bitrate: Match source (source bitrate from ffprobe, fallback 128k), fixed CBR **32k–192k** (32k, 48k, 64k, 96k, 128k, 160k, 192k), or VBR 0–9
- Sample rate conversion, mono downmix, `loudnorm` filter (only when normalize is on and split-chapters is off)
- Chapter metadata embedding (`-map_chapters 0`) when enabled and not splitting; `-map_chapters -1` for split/trimmed outputs
- Optional `-ss`/`-t` trimming for split-chapter outputs
- `-threads 0` when multithreading is on (default), otherwise `-threads 1`

### Color-coded logging

Main log tags configured in `ConverterApp._build_ui`:

- **Green** (`ok`): success (file converted OK, cover saved)
- **Red** (`err`): errors (conversion failures, internal errors, issue summary lines)
- **Navy** (`info`): informational (found files, task start/completion, batch summary)
- **Dark orange** (`warn`): warnings (ffmpeg/ffprobe issues, likely DRM-protected skips, stop notifications)

Detailed ffmpeg output is streamed untagged (`plain`) to the separate **Logs…** window.

### Distribution targets

| Method | Mechanism |
|--------|-----------|
| Microsoft Store | `m4b-converter_msix/` — local-only MSIX package with AppxManifest.xml (gitignored, not built in CI) |
| Standalone ZIP | PyInstaller `.exe` in `dist/` bundled with `README.md`, `INSTALL.md`, `CHANGELOG.md`, `LICENSE` via CI |
| Source | `pythonw inaudible_batch.py`; Desktop shortcut via `install_shortcut.py` |

### CI/CD

- **GitHub Actions** (`.github/workflows/build_exe.yml`): triggers on `v*.*.*` tags and manual `workflow_dispatch`; validates `RELEASE_TAG` against `^v\d+\.\d+\.\d+$`, pins PyInstaller 6.22.3, patches/verifies `version.txt`, builds `.exe`, creates ZIP (including `LICENSE`), publishes GitHub Release with SHA-256
- **GitLab CI** (`.gitlab-ci.yml`): mirrors the same pipeline for GitLab Releases (tags matching `^v\d+\.\d+\.\d+$`), pins PyInstaller 6.22.3, writes BOM-free `build.env`, uploads artifacts (`expire_in: 1 week`) and `install_shortcut.py`
- Both CI files remain active and consistent; both use PyInstaller with `--onefile --windowed`

## Key patterns to follow

- **No test/lint infrastructure exists** — don't assume pytest, flake8, or mypy are available
- **Windows-only** — all paths, line endings, and assumptions are Windows-native
- **Python 3.11+** is the minimum supported version
- **Separation of concerns** — keep `m4b_core.py` Tk-free and headless-importable; GUI code belongs in `inaudible_batch.py`; shortcut installation stays in `install_shortcut.py`
- **Queue-based threading** — never touch Tk widgets from worker threads; always post to the queue
- **ffprobe JSON is preferred** for metadata; ffmpeg stderr scraping is a fallback — preserve this priority
