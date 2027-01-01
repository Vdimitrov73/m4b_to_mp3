"""
m4b_core -- Tk-free core logic for the M4B to MP3 batch converter.

File discovery, filename sanitizing, ffprobe/ffmpeg metadata parsing, output
path building and unique naming, size formatting, the DRM heuristic, ffmpeg
command construction, progress parsing, and batch outcome classification. Deliberately free of any GUI imports so it stays
importable on headless machines (imports only os, sys, json, subprocess).
"""

import os
import sys
import json
import subprocess


APP_VERSION = "1.0.8"

FFMPEG_EXE_DEFAULT = r"C:\ffmpeg\bin\ffmpeg.exe"
FFPROBE_EXE_DEFAULT = r"C:\ffmpeg\bin\ffprobe.exe"

# Metadata keys that are valid tag names (used to filter ffmpeg stderr scrape).
_KNOWN_TAG_KEYS = {"title", "artist", "author", "album", "album_artist", "performer"}

# Sample rates libmp3lame can write; any other source rate is left to ffmpeg.
_MP3_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def format_file_size(num_bytes):
    """Return a human-readable file size (e.g. '142.3 MB', '1.5 KB').

    Uses 1024-based steps and returns '?' for non-numeric/negative input.
    """
    try:
        size = float(num_bytes)
    except (TypeError, ValueError):
        return "?"
    if size < 0:
        return "?"
    if size < 1024:
        return "%d B" % int(size)
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024.0
        if size < 1024 or unit == "TB":
            return "%.1f %s" % (size, unit)
    return "%.1f TB" % size


def find_m4b_files(root_dir, on_error=None):
    """Return a sorted list of all .m4b files under root_dir (recursive).

    on_error: optional callback that receives the OSError for each folder
    that could not be read.
    """
    results = []
    def _log_walk_error(e):
        print(f"Warning: could not access {e.filename}: {e}", file=sys.stderr)
        if on_error is not None:
            on_error(e)
    for dirpath, _dirs, files in os.walk(root_dir, onerror=_log_walk_error):
        for fname in files:
            if fname.lower().endswith(".m4b"):
                results.append(os.path.join(dirpath, fname))
    return sorted(results)


def sanitize_filename(name):
    """Sanitize a string so it is safe to use as a Windows filename."""
    invalid = set('<>:"/\\|?*')
    cleaned = "".join("_" if ch in invalid or ord(ch) < 32 else ch for ch in name)
    cleaned = cleaned.strip().rstrip(".")
    if cleaned.upper().split(".", 1)[0] in (
        "CON", "PRN", "AUX", "NUL",
        "COM0", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT0", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    ):
        cleaned = "_" + cleaned
    return cleaned or "output"


def clamp_filename_base(base_dir, base, suffix_len=18):
    """Clamp `base` so base_dir + base + suffix stays within a 240-char budget.

    Keeps at least 16 chars of the name even if base_dir is already very
    long (so a base_dir over about 206 chars can exceed the budget), strips trailing spaces/dots after slicing, and re-applies
    sanitize_filename so truncation cannot create a reserved device name.
    """
    budget = 240 - len(base_dir) - suffix_len
    if budget < 16:
        budget = 16
    if len(base) > budget:
        base = base[:budget].rstrip(" .")
    # MAX_PATH boundary: with a very long base_dir the 16-char floor above can
    # still yield len(base_dir) + 1 + len(base) + suffix_len >= 260. This
    # helper returns only the filename base, so callers hitting that limit
    # would need to prefix the full output path with "\\?\" (Windows only,
    # absolute base_dir only) to bypass MAX_PATH.
    return sanitize_filename(base)


def parse_ffprobe_json(data, m4b_path=""):
    """Parse an already-decoded ffprobe JSON dict.

    Returns (tags, duration, chapters, source_bitrate, skipped, sample_rate);
    mirrors the parsing that used to live inline in
    probe_metadata_and_chapters.
    """
    tags           = {}
    duration       = None
    chapters       = []
    source_bitrate = None
    skipped        = []

    fmt = data.get("format", {})
    t = fmt.get("tags", {})
    if isinstance(t, dict):
        tags = {k.lower(): v for k, v in t.items()}
    try:
        duration = float(fmt.get("duration", "0") or 0.0)
    except Exception:
        duration = None

    # bit_rate is the overall container bitrate in bps (string).
    # Round to nearest standard MP3 CBR step so LAME gets a clean
    # value (e.g. 127,813 bps -> "128k").
    try:
        raw_bps = int(fmt.get("bit_rate") or 0)
        if raw_bps > 0:
            kbps = raw_bps / 1000.0
            standards = [32, 40, 48, 56, 64, 80, 96, 112, 128,
                         160, 192, 224, 256, 320]
            source_bitrate = min(standards, key=lambda s: abs(s - kbps))
    except Exception:
        source_bitrate = None

    for i, ch in enumerate(data.get("chapters", []) or [], start=1):
        try:
            start = float(ch.get("start_time", "0") or 0.0)
            end = float(ch.get("end_time", "0") or 0.0)
        except (TypeError, ValueError, AttributeError):
            skipped.append("Chapter %d has unreadable timestamps — skipped." % i)
            print(f"Warning: skipping malformed chapter {i} in {m4b_path}", file=sys.stderr)
            continue
        if not (end > start):
            skipped.append("Chapter %d has zero/negative length — skipped." % i)
            print(f"Warning: skipping zero-length chapter {i} in {m4b_path}", file=sys.stderr)
            continue
        if duration is not None and duration > 0 and start >= duration:
            skipped.append("Chapter %d starts at/after end of file — skipped." % i)
            print(f"Warning: skipping out-of-range chapter {i} in {m4b_path}", file=sys.stderr)
            continue
        ctags = ch.get("tags", {}) or {}
        title = (ctags.get("title") if isinstance(ctags, dict) else None) or ("Chapter %d" % i)
        chapters.append((i, start, end, title))

    # Source sample rate of the first audio stream (needed after loudnorm).
    try:
        sample_rate = int((data.get("streams") or [{}])[0].get("sample_rate") or 0) or None
    except Exception:
        sample_rate = None

    return tags, duration, chapters, source_bitrate, skipped, sample_rate


def parse_ffmpeg_tag_lines(stderr_text):
    """Scrape known metadata tags from raw ffmpeg stderr text.

    Stops at the stream/chapter section so later chapter titles never
    overwrite the book-level tags (first occurrence wins).
    """
    tags = {}
    for line in stderr_text.splitlines():
        line = line.strip()
        low = line.lower()
        if low.startswith("chapters:") or low.startswith("stream #"):
            break
        if ":" not in line:
            continue
        key, _sep, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if key not in _KNOWN_TAG_KEYS:
            continue
        if val:
            tags.setdefault(key, val)
    return tags


def run_tracked(cmd, on_proc=None, timeout=30):
    """Like subprocess.run(), but passes the live process to on_proc (then None)
    so Stop and window close can terminate it."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
    )
    if on_proc is not None:
        on_proc(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        if on_proc is not None:
            on_proc(None)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def probe_metadata_and_chapters(ffmpeg_path, ffprobe_path, m4b_path,
                                on_proc=None, cancelled=None):
    """Return (tags, duration_seconds, chapters, source_bitrate, skipped, sample_rate).

    tags           : dict of lowercase metadata tags
    duration       : float seconds or None
    chapters       : list of (index, start_sec, end_sec, title_str)
    source_bitrate : int nearest standard CBR kbps (e.g. 128), or None if
                     ffprobe is unavailable or the field is missing
    skipped        : list of warning strings: chapters dropped as malformed,
                     zero-length or starting at/after end of file, and probe
                     failures or timeouts
    sample_rate    : int Hz of the first audio stream, or None
    on_proc        : optional callback that receives each probe process
    cancelled      : optional callable; True skips the ffmpeg fallback
    """
    tags           = {}
    duration       = None
    chapters       = []
    source_bitrate = None
    skipped        = []
    sample_rate    = None
    ffprobe_ok     = False

    # --- primary: ffprobe JSON -------------------------------------------------
    if ffprobe_path and os.path.isfile(ffprobe_path):
        try:
            cmd = [
                ffprobe_path,
                "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                "-show_chapters",
                "-show_streams",
                "-select_streams", "a:0",
                m4b_path,
            ]
            result = run_tracked(cmd, on_proc)
            if result.returncode == 0 and result.stdout:
                data = json.loads(result.stdout)
                ffprobe_ok = True
                tags, duration, chapters, source_bitrate, skipped, sample_rate = parse_ffprobe_json(data, m4b_path)
            else:
                skipped.append("ffprobe could not read this file (exit %d) — using basic tags only." % result.returncode)
        except subprocess.TimeoutExpired:
            # ffprobe timed out — non-fatal; fall through to ffmpeg scrape
            skipped.append("ffprobe timed out after 30 s — using basic tags only.")
        except Exception as e:
            # ffprobe failure is non-fatal; fall through to ffmpeg scrape
            skipped.append("ffprobe failed (%s) — using basic tags only." % e)
            print(f"Warning: ffprobe failed for {m4b_path}: {e}", file=sys.stderr)

    # --- fallback: scrape basic tags from ffmpeg stderr -----------------------
    # Only when ffprobe was unavailable or failed (not merely tag-less), and
    # stop at the stream/chapter section so later chapter titles never
    # overwrite the book-level tags (first occurrence wins).
    if not ffprobe_ok and not (cancelled is not None and cancelled()):
        try:
            r = run_tracked([ffmpeg_path, "-nostdin", "-i", m4b_path], on_proc)
            scraped = parse_ffmpeg_tag_lines(r.stderr or "")
            for k, v in scraped.items():
                tags.setdefault(k, v)
        except subprocess.TimeoutExpired:
            # ffmpeg scrape timed out — continue with empty tags
            skipped.append("ffmpeg tag read timed out after 30 s — naming from the file name.")
        except OSError as exc:
            # ffmpeg itself may not be available — non-fatal
            print(f"Warning: ffmpeg scrape failed for {m4b_path}: {exc}", file=sys.stderr)
        except Exception as e:
            # Any other failure is non-fatal; continue with empty tags
            print(f"Warning: ffmpeg scrape failed for {m4b_path}: {e}", file=sys.stderr)

    return tags, duration, chapters, source_bitrate, skipped, sample_rate


def build_output_paths(m4b_path, tags, pattern):
    """Build base output paths from metadata and name pattern.

    pattern: 'author_title' | 'title' | 'title_author' | 'author'
    Returns (mp3_path, cover_path, base_name).
    """
    base_dir = os.path.dirname(m4b_path)
    stem = os.path.splitext(os.path.basename(m4b_path))[0]

    author = (
        tags.get("artist")
        or tags.get("author")
        or tags.get("album_artist")
        or tags.get("performer")
        or ""
    )
    title = tags.get("title") or stem

    if pattern == "author_title":
        base = ("%s - %s" % (author, title)) if author else title
    elif pattern == "title":
        base = title
    elif pattern == "title_author":
        base = ("%s - %s" % (title, author)) if author else title
    elif pattern == "author":
        base = author or title
    else:
        base = title

    base       = clamp_filename_base(base_dir, base)
    mp3_path   = os.path.join(base_dir, base + ".mp3")
    cover_path = os.path.join(base_dir, base + " cover.jpg")
    return mp3_path, cover_path, base


def _output_taken(path, claimed=()):
    """True if path is in claimed, exists, or is being written as path + '.part'.

    A '.part' file left by a crash is not locked, so it is removed here.
    """
    if os.path.normcase(path) in claimed or os.path.exists(path):
        return True
    part = path + ".part"
    if os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            return True
    return False


def unique_path(path, claimed=()):
    """Append ' (n)' before the extension while path is taken.

    claimed: normcased paths reserved for other files in this batch.
    """
    if not _output_taken(path, claimed):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while _output_taken("%s (%d)%s" % (stem, n, ext), claimed):
        n += 1
    return "%s (%d)%s" % (stem, n, ext)


def is_likely_protected(text, paths=()):
    """Heuristic: does ffmpeg output suggest a DRM-protected or unreadable file?

    Only the tail of the output is inspected, and indented lines (the input
    Metadata:/Duration:/Stream:/Chapter dumps) plus the Input banner line
    are skipped. ffmpeg repeats the file paths in its error lines, so the
    caller passes them in `paths` and they are removed before matching. A
    title or folder containing 'drm'/'protected' therefore cannot trigger a
    false positive on an unrelated failure.
    """
    keywords = [
        "drm",
        "protected",
        "encryption",
        "encrypted",
        "failed to open",
        "unknown format",
        "operation not permitted",
    ]
    if not text:
        return False
    lines = []
    for ln in text.splitlines():
        if not ln or ln[0].isspace():
            continue
        if ln.lower().startswith("input #"):
            continue
        lines.append(ln)
    t = "\n".join(lines[-30:]).lower()
    for p in paths:
        if p:
            t = t.replace(p.lower(), "")
    return any(k in t for k in keywords)


def build_ffmpeg_cmd(ffmpeg, src, dst, settings, start=None, end=None):
    """Build an ffmpeg command for one output file according to settings."""
    cmd = [ffmpeg, "-y", "-nostdin"]

    # optional trimming (placed before -i for fast seek)
    if start is not None:
        cmd += ["-ss", "%.3f" % float(start)]
    if start is not None and end is not None:
        cmd += ["-t", "%.3f" % max(0.0, float(end - start))]

    cmd += ["-i", src]

    # sample rate
    if settings["sample_rate"] != "source":
        cmd += ["-ar", settings["sample_rate"]]
    elif (
        settings["normalize"]
        and not settings.get("split_chapters", False)
        and settings.get("source_sample_rate") in _MP3_SAMPLE_RATES
    ):
        # loudnorm outputs 192 kHz; without this the MP3 becomes 48 kHz.
        cmd += ["-ar", str(settings["source_sample_rate"])]

    # channels
    if settings["mono"]:
        cmd += ["-ac", "1"]

    # threads
    cmd += ["-threads", "0" if settings["multithread"] else "1"]

    # audio codec / bitrate
    cmd += ["-c:a", "libmp3lame"]
    mode = settings["bitrate_mode"]
    if mode == "cbr":
        cmd += ["-b:a", settings["cbr_bitrate"]]
    elif mode == "vbr":
        q = max(0, min(9, int(round(float(settings["vbr_q"])))))
        cmd += ["-q:a", str(q)]
    elif mode == "auto":
        # Use the bitrate read from the source file by ffprobe.
        # Fall back to 128k CBR if ffprobe was unavailable or returned nothing.
        br = settings.get("source_bitrate")
        if br:
            cmd += ["-b:a", "%dk" % br]
        else:
            cmd += ["-b:a", "128k"]

    # first audio stream only (MP3 holds exactly one), metadata, optional chapters
    cmd += [
        "-map", "0:a:0",
        "-id3v2_version", "3",
        "-map_metadata", "0",
    ]

    if settings["embed_chapters"] and start is None and end is None:
        cmd += ["-map_chapters", "0"]
    else:
        cmd += ["-map_chapters", "-1"]

    if settings["normalize"] and not settings.get("split_chapters", False):
        cmd += ["-af", "loudnorm"]

    # Explicit muxer: the runner writes to "<dst>.part", which has no .mp3 suffix.
    cmd += ["-f", "mp3", dst]
    return cmd


def parse_ffmpeg_time(line, duration):
    """Return the progress fraction in [0.0, 1.0] encoded in an
    ffmpeg "time=" progress line, or None.

    None when duration is missing/invalid, when the line has no
    "time=" marker, or when the timestamp cannot be parsed.
    """
    if not duration or duration <= 0:
        return None
    if "time=" not in line:
        return None
    try:
        t_str   = line.split("time=", 1)[1].split()[0]
        h, m, s = t_str.split(":")
        seconds = float(h) * 3600 + float(m) * 60 + float(s)
        return max(0.0, min(1.0, seconds / duration))
    except Exception:
        return None


def classify_batch_outcome(processed, successes, errors, stopped):
    """Classify the batch summary tail: "issues" | "ok" | "stopped".

    errors may be a list of (path, reason) tuples or an int count;
    any truthy value means at least one file had issues.
    """
    if errors:
        return "issues"
    if successes == processed and not stopped:
        return "ok"
    return "stopped"
