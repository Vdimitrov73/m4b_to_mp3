"""
M4B to MP3 Batch Converter

Batch-converts all DRM-free .m4b audiobook files found under a chosen root directory
to MP3 using ffmpeg on Windows.

Features:
- Codec: MP3 (LAME), fixed
- Bitrate: Match source by default, with options: 32k / 48k / 64k / 96k / 128k / 160k / 192k CBR / VBR slider
- Sample rate: same as source by default, can force 44100 / 48000 / 22050 / 16000
- Channels: same as source (auto-detect stereo) by default, optional mono
- Chapters: copied where ffmpeg exposes them; can disable chapter embedding
- Normalize: off by default, optional loudnorm filter (disabled when split-by-chapters)
- Output filename pattern: Author - Title (default), Title, Title - Author, Author
- Multithreading: on by default (ffmpeg -threads 0)
- Optional split by chapters into separate MP3s: "Name - <chapter title>" when a title is present, falling back to "Name - Chapter N"

The main log shows high-level tasks; the detailed ffmpeg output is available via Logs button
"""

import os
import re
import sys
import json
import ctypes
import subprocess
import threading
import time
import queue
import tkinter as tk
from tkinter import ttk, filedialog, scrolledtext, messagebox


from m4b_core import (
    APP_VERSION,
    FFMPEG_EXE_DEFAULT,
    FFPROBE_EXE_DEFAULT,
    find_m4b_files,
    format_file_size,
    clamp_filename_base,
    probe_metadata_and_chapters,
    build_output_paths,
    unique_path,
    is_likely_protected,
    build_ffmpeg_cmd,
    parse_ffmpeg_time,
    classify_batch_outcome,
    run_tracked,
)


def _settings_path():
    """Return the per-user settings.json path."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = os.path.join(appdata, "m4b-converter")
    else:
        base = os.path.join(os.path.expanduser("~"), ".m4b-converter")
    return os.path.join(base, "settings.json")


def _restorable_geometry(geometry):
    """Drop a saved window position whose title bar is on no connected monitor."""
    m = re.match(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$", geometry.strip())
    if not m or not hasattr(ctypes, "windll"):
        return geometry
    w, h, x, y = (int(v) for v in m.groups())
    monitor_from_rect = ctypes.windll.user32.MonitorFromRect
    monitor_from_rect.restype = ctypes.c_void_p
    title_bar = (ctypes.c_long * 4)(x, y, x + w, y + 30)   # RECT
    if monitor_from_rect(ctypes.byref(title_bar), 0):       # MONITOR_DEFAULTTONULL
        return geometry
    return "%dx%d" % (w, h)


def _when_unlocked(action, *args, timeout=3.0):
    """Run a file action, retrying while Windows reports the file as in use.

    A file can stay locked for a moment after ffmpeg exits (handle release,
    virus scanner). Re-raises the PermissionError after `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            return action(*args)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _format_duration(seconds):
    """Format seconds as M:SS or H:MM:SS."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%d:%02d" % (minutes, secs)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class ConverterApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"M4B to MP3 Batch Converter v{APP_VERSION}")
        self.resizable(True, True)
        self.minsize(840, 640)

        self._queue        = queue.Queue()
        self._thread       = None
        self._scan_thread  = None
        self._scanning     = False
        self._scan_root    = ""
        self._stop_event   = threading.Event()
        self._files        = []
        self._file_checks  = []   # list of BooleanVar, one per scanned file
        self._current_proc = None   # ffmpeg Popen; killed immediately on Stop
        self._current_dst  = None   # output path of the running ffmpeg job

        # progress state
        self._overall_total    = 0
        self._overall_done     = 0
        self._file_fraction    = 0.0
        self._batch_start_time = None
        self._batch_running    = False

        # detailed log state
        self._detail_log    = []
        self._detail_window = None
        self._detail_text   = None

        # audio settings (defaults)
        self._bitrate_mode = tk.StringVar(value="auto")   # auto | cbr | vbr
        self._cbr_bitrate  = tk.StringVar(value="128k")  # 32k / 48k / 64k / 96k / 128k / 160k / 192k
        self._vbr_q        = tk.IntVar(value=5)          # 0..9

        self._sample_rate  = tk.StringVar(value="source")
        self._auto_stereo  = tk.BooleanVar(value=True)
        self._mono         = tk.BooleanVar(value=False)

        self._normalize       = tk.BooleanVar(value=False)
        self._embed_chapters  = tk.BooleanVar(value=True)
        self._split_chapters  = tk.BooleanVar(value=False)
        self._multithread     = tk.BooleanVar(value=True)
        self._skip_existing   = tk.BooleanVar(value=False)

        self._name_pattern    = tk.StringVar(value="author_title")
        self._progress_mode   = tk.StringVar(value="overall")
        self._progress_text   = tk.StringVar(value="")

        self._build_ui()
        self._load_settings()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------
    def _build_ui(self):
        PAD = {"padx": 8, "pady": 4}

        # Root directory
        r1 = ttk.Frame(self)
        r1.pack(fill=tk.X, **PAD)
        ttk.Label(r1, text="Root directory:").pack(side=tk.LEFT)
        self._dir_var = tk.StringVar(
            value=os.path.join(os.path.expanduser("~"), "Downloads")
        )
        ttk.Entry(r1, textvariable=self._dir_var, width=60).pack(
            side=tk.LEFT, padx=(4, 0), expand=True, fill=tk.X
        )
        ttk.Button(r1, text="Browse…", command=self._browse_dir).pack(
            side=tk.LEFT, padx=(4, 0)
        )

        # ffmpeg
        r2 = ttk.Frame(self)
        r2.pack(fill=tk.X, **PAD)
        ttk.Label(r2, text="ffmpeg.exe:").pack(side=tk.LEFT)
        self._ffmpeg_var = tk.StringVar(value=FFMPEG_EXE_DEFAULT)
        ttk.Entry(r2, textvariable=self._ffmpeg_var, width=60).pack(
            side=tk.LEFT, padx=(4, 0), expand=True, fill=tk.X
        )
        ttk.Button(r2, text="Browse…", command=self._browse_ffmpeg).pack(
            side=tk.LEFT, padx=(4, 0)
        )

        # ffprobe
        r3 = ttk.Frame(self)
        r3.pack(fill=tk.X, **PAD)
        ttk.Label(r3, text="ffprobe.exe (optional):").pack(side=tk.LEFT)
        self._ffprobe_var = tk.StringVar(value=FFPROBE_EXE_DEFAULT)
        ttk.Entry(r3, textvariable=self._ffprobe_var, width=60).pack(
            side=tk.LEFT, padx=(4, 0), expand=True, fill=tk.X
        )
        ttk.Button(r3, text="Browse…", command=self._browse_ffprobe).pack(
            side=tk.LEFT, padx=(4, 0)
        )

        # Audio settings frame
        sf = ttk.LabelFrame(self, text="Audio settings")
        sf.pack(fill=tk.X, **PAD)

        # Bitrate row
        br = ttk.Frame(sf)
        br.pack(fill=tk.X, pady=2)
        ttk.Label(br, text="Bitrate:").pack(side=tk.LEFT)

        auto_rb = ttk.Radiobutton(
            br, text="Match source", value="auto", variable=self._bitrate_mode
        )
        auto_rb.pack(side=tk.LEFT, padx=(4, 0))
        ToolTip(
            auto_rb,
            "Use the source file's bitrate (read by ffprobe) as CBR output.\n"
            "Falls back to 128k CBR if ffprobe is unavailable.",
        )

        ttk.Radiobutton(
            br, text="CBR", value="cbr", variable=self._bitrate_mode
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Combobox(
            br,
            width=6,
            state="readonly",
            textvariable=self._cbr_bitrate,
            values=["32k", "48k", "64k", "96k", "128k", "160k", "192k"],
        ).pack(side=tk.LEFT, padx=(2, 0))

        ttk.Radiobutton(
            br, text="VBR", value="vbr", variable=self._bitrate_mode
        ).pack(side=tk.LEFT, padx=(8, 0))

        self._vbr_label = tk.StringVar(value="VBR mode: 5 (lower = higher quality)")
        ttk.Label(br, textvariable=self._vbr_label).pack(side=tk.LEFT, padx=(8, 0))
        self._vbr_scale = ttk.Scale(
            br,
            from_=0,
            to=9,
            orient=tk.HORIZONTAL,
            variable=self._vbr_q,
            command=self._on_vbr_change,
        )
        self._vbr_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        ToolTip(
            self._vbr_scale,
            "VBR quality setting 0–9.\n"
            "Lower = higher quality, larger files.\n"
            "Higher = lower quality, smaller files.",
        )

        # Sample rate / channels row
        sr = ttk.Frame(sf)
        sr.pack(fill=tk.X, pady=2)
        ttk.Label(sr, text="Sample rate:").pack(side=tk.LEFT)
        ttk.Combobox(
            sr,
            width=10,
            state="readonly",
            textvariable=self._sample_rate,
            values=["source", "44100", "48000", "22050", "16000"],
        ).pack(side=tk.LEFT, padx=(4, 0))

        ttk.Label(sr, text="Channels:").pack(side=tk.LEFT, padx=(12, 0))
        self._auto_stereo_cb = ttk.Checkbutton(
            sr,
            text="Auto detect Stereo",
            variable=self._auto_stereo,
            command=self._update_channel_state,
        )
        self._auto_stereo_cb.pack(side=tk.LEFT, padx=(4, 0))
        ToolTip(self._auto_stereo_cb, "Keep channels as in source (auto detect stereo).")

        self._mono_cb = ttk.Checkbutton(sr, text="Mono", variable=self._mono)
        self._mono_cb.pack(side=tk.LEFT, padx=(4, 0))
        ToolTip(self._mono_cb, "Force mono output when Auto detect Stereo is off.")

        # Toggles row
        toggles = ttk.Frame(sf)
        toggles.pack(fill=tk.X, pady=2)

        self._normalize_cb = ttk.Checkbutton(
            toggles,
            text="Normalize",
            variable=self._normalize,
            command=self._on_normalize_or_split_change,
        )
        self._normalize_cb.pack(side=tk.LEFT)
        ToolTip(
            self._normalize_cb,
            "Apply loudnorm filter for consistent volume.\n"
            "Disabled when Split by chapters is on\n"
            "(each chapter would be normalized independently).",
        )

        ttk.Checkbutton(
            toggles, text="Embed MP3 chapters", variable=self._embed_chapters
        ).pack(side=tk.LEFT, padx=(8, 0))

        self._split_cb = ttk.Checkbutton(
            toggles,
            text="Split by chapters (Name - Chapter N)",
            variable=self._split_chapters,
            command=self._on_normalize_or_split_change,
        )
        self._split_cb.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Checkbutton(
            toggles, text="Multithreading (ffmpeg)", variable=self._multithread
        ).pack(side=tk.LEFT, padx=(8, 0))

        self._skip_existing_cb = ttk.Checkbutton(
            toggles, text="Skip existing MP3s", variable=self._skip_existing
        )
        self._skip_existing_cb.pack(side=tk.LEFT, padx=(8, 0))
        ToolTip(
            self._skip_existing_cb,
            "Skip files whose output MP3 already exists (> 1 KB).\n"
            "Only applies to single-file output (not split chapters).",
        )

        # Name pattern row
        names = ttk.Frame(sf)
        names.pack(fill=tk.X, pady=2)
        ttk.Label(names, text="Output name:").pack(side=tk.LEFT)
        ttk.Combobox(
            names,
            width=25,
            state="readonly",
            textvariable=self._name_pattern,
            values=["author_title", "title", "title_author", "author"],
        ).pack(side=tk.LEFT, padx=(4, 0))

        # Scan row — Scan / Select All / Clear All / summary
        r4 = ttk.Frame(self)
        r4.pack(fill=tk.X, **PAD)
        self._scan_btn = ttk.Button(r4, text="Scan", command=self._scan)
        self._scan_btn.pack(side=tk.LEFT)
        ttk.Button(r4, text="Select All", command=self._select_all).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(r4, text="Clear All", command=self._clear_all).pack(
            side=tk.LEFT, padx=(4, 0)
        )
        self._summary_var = tk.StringVar(value="")
        ttk.Label(r4, textvariable=self._summary_var, foreground="navy").pack(
            side=tk.LEFT, padx=(10, 0)
        )

        # Progress bar + mode toggle
        prog_frame = ttk.Frame(self)
        prog_frame.pack(fill=tk.X, **PAD)
        self._progress = ttk.Progressbar(
            prog_frame, orient=tk.HORIZONTAL, mode="determinate"
        )
        self._progress.pack(side=tk.LEFT, fill=tk.X, expand=True)

        mode_frame = ttk.Frame(prog_frame)
        mode_frame.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Radiobutton(
            mode_frame,
            text="Total",
            value="overall",
            variable=self._progress_mode,
            command=self._refresh_progressbar,
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            mode_frame,
            text="Current file",
            value="file",
            variable=self._progress_mode,
            command=self._refresh_progressbar,
        ).pack(side=tk.LEFT, padx=(4, 0))

        # Status label
        self._status_var = tk.StringVar(value="Ready.")
        ttk.Label(self, textvariable=self._status_var, anchor=tk.W).pack(
            fill=tk.X, padx=8
        )

        # Percent label centred under the bar
        ttk.Label(self, textvariable=self._progress_text, anchor=tk.CENTER).pack(
            fill=tk.X
        )

        # ── Resizable file checklist / main log split ─────────────────────
        paned = tk.PanedWindow(
            self, orient=tk.VERTICAL, sashwidth=6, sashrelief=tk.RAISED
        )
        paned.pack(fill=tk.BOTH, expand=True, **PAD)

        # Top pane: file checklist (scrollable inner frame for the checkboxes)
        fl = ttk.LabelFrame(paned, text="Files to convert")

        fl_canvas = tk.Canvas(fl, highlightthickness=0)
        fl_sb     = ttk.Scrollbar(fl, orient=tk.VERTICAL, command=fl_canvas.yview)
        fl_canvas.configure(yscrollcommand=fl_sb.set)
        fl_sb.pack(side=tk.RIGHT, fill=tk.Y)
        fl_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._check_frame = ttk.Frame(fl_canvas)
        self._check_frame_id = fl_canvas.create_window(
            (0, 0), window=self._check_frame, anchor="nw"
        )
        self._fl_canvas = fl_canvas

        def _on_frame_configure(event):
            fl_canvas.configure(scrollregion=fl_canvas.bbox("all"))

        def _on_canvas_configure(event):
            fl_canvas.itemconfig(self._check_frame_id, width=event.width)

        self._check_frame.bind("<Configure>", _on_frame_configure)
        fl_canvas.bind("<Configure>", _on_canvas_configure)

        # Mouse-wheel scrolling inside the checklist
        fl_canvas.bind("<MouseWheel>", self._on_checklist_mousewheel)
        self._check_frame.bind("<MouseWheel>", self._on_checklist_mousewheel)

        paned.add(fl, minsize=90, height=140)

        # Bottom pane: main log (high level)
        log_frame = ttk.Frame(paned)
        self._log = scrolledtext.ScrolledText(
            log_frame, state=tk.DISABLED, height=12, font=("Consolas", 9)
        )
        self._log.pack(fill=tk.BOTH, expand=True)
        self._log.tag_config("ok",   foreground="green")
        self._log.tag_config("err",  foreground="red")
        self._log.tag_config("info", foreground="navy")
        self._log.tag_config("warn", foreground="darkorange")

        paned.add(log_frame, minsize=100)
        self._paned = paned

        # Bottom buttons
        bot = ttk.Frame(self)
        bot.pack(fill=tk.X, **PAD)
        self._start_btn = ttk.Button(
            bot, text="Start Conversion", command=self._start, state=tk.DISABLED
        )
        self._start_btn.pack(side=tk.LEFT)
        self._stop_btn = ttk.Button(
            bot, text="Stop", command=self._stop, state=tk.DISABLED
        )
        self._stop_btn.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(bot, text="Clear Log", command=self._clear_log).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(bot, text="Logs…", command=self._open_logs).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(bot, text="Open Folder", command=self._open_folder).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(bot, text="About", command=self._show_about).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(bot, text="Quit", command=self._on_close).pack(side=tk.RIGHT)

        # initial widget states
        self._update_channel_state()
        self._on_normalize_or_split_change()

    # ------------------------------------------------------------------
    def _refresh_progressbar(self):
        mode    = self._progress_mode.get()
        max_val = max(self._overall_total, 1)

        if mode == "overall":
            value = min(self._overall_done + self._file_fraction, max_val)
            self._progress["maximum"] = max_val
            self._progress["value"]   = value
            pct = int(round((value / max_val) * 100)) if max_val > 0 else 0
        else:
            value = int(self._file_fraction * 100)
            self._progress["maximum"] = 100
            self._progress["value"]   = value
            pct = value

        # Overall fraction is used for the ETA regardless of display mode.
        if self._overall_total > 0:
            overall_frac = min(
                1.0, (self._overall_done + self._file_fraction) / self._overall_total
            )
        else:
            overall_frac = 0.0

        text = "%d%%" % pct
        if self._batch_start_time is not None:
            elapsed = max(0.0, time.monotonic() - self._batch_start_time)
            text += "  (Elapsed: %s" % _format_duration(elapsed)
            if self._batch_running and 0.01 <= overall_frac <= 0.999:
                eta = elapsed * (1.0 - overall_frac) / overall_frac
                text += " | ETA: ~%s" % _format_duration(eta)
            text += ")"
        self._progress_text.set(text)

    # ------------------------------------------------------------------
    def _show_about(self):
        messagebox.showinfo(
            "About M4B to MP3 Batch Converter",
            "M4B to MP3 Batch Converter\n"
            "Version %s\n\n"
            "Python %s\n"
            "License: MIT\n\n"
            "Converts DRM-free .m4b audiobooks to MP3 using the external "
            "ffmpeg and ffprobe executables."
            % (APP_VERSION, sys.version.split()[0]),
            parent=self,
        )

    def _open_folder(self):
        root = self._dir_var.get().strip()
        if not os.path.isdir(root):
            messagebox.showerror("Error", "Directory not found\n" + root)
            return
        try:
            os.startfile(root)
        except (OSError, AttributeError) as exc:
            messagebox.showerror("Error", "Could not open folder:\n%s" % exc)

    # ------------------------------------------------------------------
    def _load_settings(self):
        """Load persisted UI settings, ignoring missing/corrupt files."""
        try:
            with open(_settings_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, TypeError, RecursionError):
            return
        if not isinstance(data, dict):
            return

        def _set_str(key, var, allowed=None):
            val = data.get(key)
            if isinstance(val, str) and (allowed is None or val in allowed):
                var.set(val)

        def _set_bool(key, var):
            val = data.get(key)
            if isinstance(val, bool):
                var.set(val)

        _set_str("root_dir", self._dir_var)
        _set_str("ffmpeg_path", self._ffmpeg_var)
        _set_str("ffprobe_path", self._ffprobe_var)
        _set_str("bitrate_mode", self._bitrate_mode, {"auto", "cbr", "vbr"})
        _set_str(
            "cbr_bitrate",
            self._cbr_bitrate,
            {"32k", "48k", "64k", "96k", "128k", "160k", "192k"},
        )
        vbr = data.get("vbr_q")
        if isinstance(vbr, (int, float)) and not isinstance(vbr, bool):
            v = max(0, min(9, int(round(vbr))))
            self._vbr_q.set(v)
            self._vbr_label.set("VBR mode: %d (lower = higher quality)" % v)
        _set_str(
            "sample_rate",
            self._sample_rate,
            {"source", "44100", "48000", "22050", "16000"},
        )
        _set_bool("auto_stereo", self._auto_stereo)
        _set_bool("mono", self._mono)
        _set_bool("normalize", self._normalize)
        _set_bool("embed_chapters", self._embed_chapters)
        _set_bool("split_chapters", self._split_chapters)
        _set_bool("multithread", self._multithread)
        _set_bool("skip_existing", self._skip_existing)
        _set_str(
            "name_pattern",
            self._name_pattern,
            {"author_title", "title", "title_author", "author"},
        )
        _set_str("progress_mode", self._progress_mode, {"overall", "file"})

        # Re-apply dependent widget states after loading stored values.
        self._update_channel_state()
        self._on_normalize_or_split_change()

        geometry = data.get("geometry")
        if isinstance(geometry, str) and geometry.strip():
            try:
                self.geometry(_restorable_geometry(geometry))
            except tk.TclError:
                pass

        sash_y = data.get("sash_y")
        if (
            isinstance(sash_y, int)
            and not isinstance(sash_y, bool)
            and sash_y >= 0
        ):
            try:
                self.update_idletasks()
                self._paned.sash_place(0, 0, sash_y)
            except tk.TclError:
                pass

    def _save_settings(self):
        """Persist UI settings; failures never prevent closing."""
        try:
            data = {
                "root_dir": self._dir_var.get(),
                "ffmpeg_path": self._ffmpeg_var.get(),
                "ffprobe_path": self._ffprobe_var.get(),
                "bitrate_mode": self._bitrate_mode.get(),
                "cbr_bitrate": self._cbr_bitrate.get(),
                "vbr_q": int(self._vbr_q.get()),
                "sample_rate": self._sample_rate.get(),
                "auto_stereo": bool(self._auto_stereo.get()),
                "mono": bool(self._mono.get()),
                "normalize": bool(self._normalize.get()),
                "embed_chapters": bool(self._embed_chapters.get()),
                "split_chapters": bool(self._split_chapters.get()),
                "multithread": bool(self._multithread.get()),
                "skip_existing": bool(self._skip_existing.get()),
                "name_pattern": self._name_pattern.get(),
                "progress_mode": self._progress_mode.get(),
            }
            try:
                data["geometry"] = self.geometry()
            except tk.TclError:
                pass
            try:
                data["sash_y"] = int(self._paned.sash_coord(0)[1])
            except (tk.TclError, IndexError, TypeError, ValueError):
                pass
            path = _settings_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError, tk.TclError):
            pass

    # ------------------------------------------------------------------
    def _open_logs(self):
        if self._detail_window is not None and self._detail_window.winfo_exists():
            self._detail_window.lift()
            return

        win  = tk.Toplevel(self)
        win.title("Detailed log")
        win.minsize(800, 500)
        text = scrolledtext.ScrolledText(win, state=tk.NORMAL, font=("Consolas", 9))
        text.pack(fill=tk.BOTH, expand=True)

        self._detail_window = win
        self._detail_text   = text

        for line in self._detail_log:
            text.insert(tk.END, line)
        text.see(tk.END)
        text.config(state=tk.DISABLED)

    # ------------------------------------------------------------------
    _DETAIL_LOG_MAX = 50000  # ~50k lines ≈ 10–20 MB depending on line length

    def _append_detail(self, text):
        self._detail_log.append(text)
        trimmed = False
        if len(self._detail_log) > self._DETAIL_LOG_MAX:
            self._detail_log = self._detail_log[-self._DETAIL_LOG_MAX // 2:]
            trimmed = True
        if (
            self._detail_text is not None
            and self._detail_window is not None
            and self._detail_window.winfo_exists()
        ):
            self._detail_text.config(state=tk.NORMAL)
            self._detail_text.insert(tk.END, text)
            if trimmed:
                # Keep the Tk widget bounded too: drop the oldest lines so it
                # retains roughly the newest half (same as _detail_log).
                keep = self._DETAIL_LOG_MAX // 2
                try:
                    widget_lines = int(
                        self._detail_text.index("end-1c").split(".")[0]
                    )
                except (tk.TclError, ValueError):
                    widget_lines = 0
                trim_lines = widget_lines - keep
                if trim_lines > 0:
                    self._detail_text.delete("1.0", f"{trim_lines}.0")
            self._detail_text.see(tk.END)
            self._detail_text.config(state=tk.DISABLED)

    # ------------------------------------------------------------------
    def _update_channel_state(self):
        """Enable/disable Mono checkbox based on Auto detect Stereo."""
        if self._auto_stereo.get():
            self._mono.set(False)
            self._mono_cb.state(["disabled"])
        else:
            self._mono_cb.state(["!disabled"])

    def _on_normalize_or_split_change(self):
        """Turn off and disable Normalize while Split by chapters is on."""
        if self._split_chapters.get():
            if self._normalize.get():
                self._normalize.set(False)
            self._normalize_cb.state(["disabled"])
        else:
            self._normalize_cb.state(["!disabled"])

    # ------------------------------------------------------------------
    def _on_vbr_change(self, value):
        """Snap VBR scale to integer positions and update label."""
        try:
            v = int(round(float(value)))
        except Exception:
            v = self._vbr_q.get()
        v = max(0, min(9, v))
        if v != self._vbr_q.get():
            self._vbr_q.set(v)
        self._vbr_label.set("VBR mode: %d (lower = higher quality)" % v)

    # ------------------------------------------------------------------
    def _browse_dir(self):
        d = filedialog.askdirectory(
            title="Select root directory", initialdir=self._dir_var.get()
        )
        if d:
            self._dir_var.set(d)

    def _browse_ffmpeg(self):
        f = filedialog.askopenfilename(
            title="Select ffmpeg.exe",
            filetypes=[("Executable", "*.exe"), ("All files", "*.*")],
        )
        if f:
            self._ffmpeg_var.set(f)

    def _browse_ffprobe(self):
        f = filedialog.askopenfilename(
            title="Select ffprobe.exe (optional)",
            filetypes=[("Executable", "*.exe"), ("All files", "*.*")],
        )
        if f:
            self._ffprobe_var.set(f)

    # ------------------------------------------------------------------
    def _on_checklist_mousewheel(self, event):
        self._fl_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _populate_checklist(self):
        """Rebuild the file checklist from self._files (all checked by default)."""
        for widget in self._check_frame.winfo_children():
            widget.destroy()
        self._file_checks = []
        root = self._scan_root or self._dir_var.get().strip()
        for path in self._files:
            var = tk.BooleanVar(value=True)
            self._file_checks.append(var)
            try:
                display_path = os.path.relpath(path, root) if root else path
            except ValueError:
                display_path = path
            try:
                size_text = format_file_size(os.path.getsize(path))
            except OSError:
                size_text = "?"
            cb = ttk.Checkbutton(
                self._check_frame,
                text="%s (%s)" % (display_path, size_text),
                variable=var,
                command=self._update_summary,
            )
            cb.pack(anchor=tk.W, padx=4, pady=1)
            cb.bind("<MouseWheel>", self._on_checklist_mousewheel)
        self._fl_canvas.yview_moveto(0)

    def _selected_files(self):
        """Return the subset of self._files that are checked."""
        return [f for f, v in zip(self._files, self._file_checks) if v.get()]

    def _update_summary(self):
        n_total    = len(self._files)
        selected   = self._selected_files()
        n_selected = len(selected)
        if n_total == 0:
            self._summary_var.set("")
        else:
            total_size = 0
            for f in selected:
                try:
                    total_size += os.path.getsize(f)
                except OSError:
                    pass
            self._summary_var.set(
                "Found %d .m4b file%s — %d selected (%s)"
                % (
                    n_total,
                    "s" if n_total != 1 else "",
                    n_selected,
                    format_file_size(total_size),
                )
            )
        busy = self._scanning or (self._thread is not None and self._thread.is_alive())
        self._start_btn.config(
            state=tk.NORMAL if (n_selected > 0 and not busy) else tk.DISABLED
        )

    def _select_all(self):
        for v in self._file_checks:
            v.set(True)
        self._update_summary()

    def _clear_all(self):
        for v in self._file_checks:
            v.set(False)
        self._update_summary()

    # ------------------------------------------------------------------
    def _scan(self):
        if self._thread is not None and self._thread.is_alive():
            messagebox.showinfo("Busy", "Stop the current conversion before scanning.")
            return
        if self._scanning:
            return
        root = self._dir_var.get().strip()
        if not os.path.isdir(root):
            messagebox.showerror("Error", "Directory not found\n" + root)
            return

        self._scanning = True
        self._batch_start_time = None
        self._scan_btn.config(state=tk.DISABLED)
        self._start_btn.config(state=tk.DISABLED)
        self._status_var.set("Scanning...")

        def _scan_worker():
            unreadable = []
            try:
                files = find_m4b_files(root, on_error=unreadable.append)
                error = None
            except Exception as exc:
                files = []
                error = exc
            # Tk is only touched from the main thread; _poll_queue picks this up.
            self._queue.put(("scan_done", (root, files, error, unreadable)))

        self._scan_thread = threading.Thread(
            target=_scan_worker, name="m4b-scan", daemon=True
        )
        self._scan_thread.start()
        self.after(100, self._poll_queue)

    def _on_scan_done(self, root, files, error, unreadable=()):
        """Main-thread callback: populate the checklist from a background scan."""
        self._scanning = False
        self._scan_thread = None
        self._batch_start_time = None
        self._batch_running = False
        self._scan_btn.config(state=tk.NORMAL)
        if error is not None:
            self._status_var.set("Scan failed.")
            self._refresh_progressbar()
            self._log_append("Scan failed: %s\n" % error, "err")
            self._update_summary()
            return
        self._scan_root      = root
        self._files         = files
        n                   = len(self._files)
        self._overall_total = n
        self._overall_done  = 0
        self._file_fraction = 0.0
        self._refresh_progressbar()
        self._populate_checklist()
        self._update_summary()
        self._status_var.set("Ready.")
        self._log_append("Scanned: %s\nFound %d .m4b file(s).\n" % (root, n), "info")
        for f in self._files:
            self._log_append("  " + f + "\n")
        if unreadable:
            self._log_append(
                "Could not read %d folder(s); books inside are not listed:\n" % len(unreadable), "warn"
            )
            for exc in unreadable[:20]:
                self._log_append("  %s\n" % exc.filename, "warn")
        self._start_btn.config(state=tk.NORMAL if n > 0 else tk.DISABLED)

    # ------------------------------------------------------------------
    def _start(self):
        ffmpeg  = self._ffmpeg_var.get().strip()
        ffprobe = self._ffprobe_var.get().strip()

        if self._thread is not None and self._thread.is_alive():
            messagebox.showinfo("Busy", "A conversion is already running.")
            return

        if not os.path.isfile(ffmpeg):
            messagebox.showerror("ffmpeg not found", "Cannot find ffmpeg.exe at\n" + ffmpeg)
            return
        if not self._files:
            messagebox.showinfo("Nothing to do", "No .m4b files found. Run Scan first.")
            return

        selected = self._selected_files()
        if not selected:
            messagebox.showinfo("Nothing to do", "No files selected. Check at least one file.")
            return
        if ffprobe and not os.path.isfile(ffprobe):
            if not messagebox.askyesno(
                "ffprobe not found",
                "ffprobe.exe not found at\n%s\n\nContinue without it?" % ffprobe,
            ):
                return
            ffprobe = ""

        settings = {
            "bitrate_mode":   self._bitrate_mode.get(),
            "cbr_bitrate":    self._cbr_bitrate.get(),
            "vbr_q":          float(self._vbr_q.get()),
            "sample_rate":    self._sample_rate.get(),
            "mono":           bool(self._mono.get()),
            "normalize":      bool(self._normalize.get()),
            "embed_chapters": bool(self._embed_chapters.get()),
            "split_chapters": bool(self._split_chapters.get()),
            "multithread":    bool(self._multithread.get()),
            "skip_existing":  bool(self._skip_existing.get()),
            "name_pattern":   self._name_pattern.get(),
        }

        self._stop_event.clear()
        self._start_btn.config(state=tk.DISABLED)
        self._stop_btn.config(state=tk.NORMAL)
        self._overall_total = len(selected)
        self._overall_done  = 0
        self._file_fraction = 0.0
        self._batch_start_time = time.monotonic()
        self._batch_running = True
        self._refresh_progressbar()

        self._thread = threading.Thread(
            target=self._worker,
            args=(selected, ffmpeg, ffprobe, settings),
            daemon=True,
        )
        self._thread.start()
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------------
    def _track_proc(self, proc):
        """Record a probe or cover process so Stop and close can terminate it."""
        self._current_proc = proc
        if proc is not None and self._stop_event.is_set():
            try:
                proc.terminate()
            except OSError:
                pass

    def _stop(self):
        self._stop_event.set()
        proc = self._current_proc
        keep_enabled = False
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                # terminate() failed — escalate to kill() and keep Stop
                # enabled if the process is still alive.
                try:
                    proc.kill()
                except OSError:
                    pass
                keep_enabled = proc.poll() is None
            self._log_append("Stop requested — terminating current ffmpeg job…\n", "warn")
        else:
            self._log_append("Stop requested.\n", "warn")
        self._stop_btn.config(
            state=tk.NORMAL if keep_enabled else tk.DISABLED
        )

    # ------------------------------------------------------------------
    def _on_close(self):
        """Window close / Quit: stop the running ffmpeg, remove its partial
        output, then destroy the window."""
        self._stop_event.set()
        proc = self._current_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        dst = self._current_dst
        # Only remove the output when the process did not complete successfully
        # (returncode == 0 means ffmpeg finished and the MP3 is valid).
        if proc is not None and proc.returncode != 0 and dst and os.path.exists(dst):
            try:
                _when_unlocked(os.remove, dst, timeout=1.0)
            except OSError:
                pass
        self._save_settings()
        self.destroy()

    # ------------------------------------------------------------------
    def _clear_log(self):
        self._log.config(state=tk.NORMAL)
        self._log.delete("1.0", tk.END)
        self._log.config(state=tk.DISABLED)
        self._detail_log.clear()
        if (
            self._detail_text is not None
            and self._detail_window is not None
            and self._detail_window.winfo_exists()
        ):
            self._detail_text.config(state=tk.NORMAL)
            self._detail_text.delete("1.0", tk.END)
            self._detail_text.config(state=tk.DISABLED)

    # ------------------------------------------------------------------
    def _worker(self, files, ffmpeg, ffprobe, settings):
        try:
            self._convert_all(files, ffmpeg, ffprobe, settings)
        except Exception as exc:
            self._queue.put(("err", "Internal error — batch aborted: %s\n" % exc))
        finally:
            self._queue.put(("done", None))

    def _convert_all(self, files, ffmpeg, ffprobe, settings):
        total           = len(files)
        errors          = []
        successes       = 0
        protected_count = 0
        skipped_count   = 0
        processed       = 0
        claimed         = set()   # outputs owned by earlier files in this batch

        for idx, m4b in enumerate(files, start=1):
            if self._stop_event.is_set():
                self._queue.put(("warn", "Stopped by user.\n"))
                break

            self._queue.put(("info", "\n[%d/%d] %s\n" % (idx, total, os.path.basename(m4b))))
            self._queue.put(("info", "       %s\n" % m4b))
            self._queue.put(("status", "Converting %d/%d: %s" % (idx, total, os.path.basename(m4b))))

            processed += 1
            # Per-file copy of settings: probing injects source_bitrate for
            # "Match source" mode without mutating the dict shared across files.
            file_settings = dict(settings)
            mp3_path = None
            cover_path = None
            base_name = ""
            split = False
            chap_files = []
            completed_chaps = []
            file_status = "ok"
            try:
                tags, duration, chapters, source_bitrate, probe_warnings, sample_rate = probe_metadata_and_chapters(
                    ffmpeg, ffprobe, m4b,
                    on_proc=self._track_proc, cancelled=self._stop_event.is_set,
                )
                if self._stop_event.is_set():
                    self._queue.put(("warn", "Stopped by user.\n"))
                    break
                for warning in probe_warnings:
                    self._queue.put(("warn", "  %s\n" % warning))
                # Inject per-file source bitrate so build_ffmpeg_cmd can use it
                # when "Match source" (auto) mode is selected.
                file_settings["source_bitrate"] = source_bitrate
                file_settings["source_sample_rate"] = sample_rate
                if file_settings["bitrate_mode"] == "auto":
                    if source_bitrate:
                        self._queue.put(("info", "  Source bitrate: %dk (match source)\n" % source_bitrate))
                    else:
                        self._queue.put(("warn", "  Source bitrate unknown (ffprobe unavailable) — using 128k\n"))
                mp3_path, cover_path, base_name = build_output_paths(
                    m4b, tags, file_settings["name_pattern"]
                )
                split = file_settings["split_chapters"] and bool(chapters)
                if file_settings.get("skip_existing") and not split:
                    # A name already used by another source in this batch is that
                    # book's output, not this one's: look at the next " (n)" name.
                    stem, ext = os.path.splitext(mp3_path)
                    candidate, n = mp3_path, 2
                    while os.path.normcase(candidate) in claimed:
                        candidate = "%s (%d)%s" % (stem, n, ext)
                        n += 1
                    try:
                        already_exists = (
                            os.path.isfile(candidate)
                            and os.path.getsize(candidate) > 1024
                        )
                    except OSError:
                        already_exists = False
                    if already_exists:
                        mp3_path = candidate
                        claimed.add(os.path.normcase(mp3_path))
                        self._queue.put((
                            "info",
                            "  Skipped (already exists): %s\n" % mp3_path,
                        ))
                        self._queue.put(("progress", idx))
                        skipped_count += 1
                        continue
                if split:
                    cover_path = unique_path(cover_path)
                else:
                    # Same tags in one dir (or a previous run) must not silently
                    # overwrite via '-y' (re-runs accumulate " (n)" names).
                    mp3_path = unique_path(mp3_path, claimed)
                    claimed.add(os.path.normcase(mp3_path))
                    cover_path = os.path.splitext(mp3_path)[0] + " cover.jpg"
                    cover_path = unique_path(cover_path)
                if split:
                    self._queue.put(("info", "  -> %s (one MP3 per chapter)\n" % os.path.dirname(mp3_path)))
                else:
                    self._queue.put(("info", "  -> %s\n" % mp3_path))

                if file_settings["split_chapters"] and not chapters:
                    self._queue.put((
                        "warn",
                        "  No chapter data available — converting as single file.\n",
                    ))

                if split:
                    self._queue.put(("info", "  Splitting by %d chapter(s)…\n" % len(chapters)))
                    book_len  = sum(e - s for _i, s, e, _t in chapters) or 1.0
                    book_done = 0.0
                    for chap_idx, start, end, chap_title in chapters:
                        if self._stop_event.is_set():
                            if file_status == "ok":
                                file_status = "stopped"
                            break
                        # Shorten the book part first so the chapter title survives.
                        part_title = chap_title or ("Chapter %d" % chap_idx)
                        book_part = clamp_filename_base(
                            os.path.dirname(mp3_path), base_name,
                            suffix_len=18 + 3 + min(len(part_title), 60),
                        )
                        chap_base = clamp_filename_base(
                            os.path.dirname(mp3_path),
                            "%s - %s" % (book_part, part_title),
                        )
                        chap_mp3 = os.path.join(os.path.dirname(mp3_path), chap_base + ".mp3")
                        n = 2
                        while chap_mp3 in chap_files:  # dup title would be silently overwritten by '-y'
                            chap_mp3 = os.path.join(os.path.dirname(mp3_path),
                                                    "%s (%d).mp3" % (chap_base, n))
                            n += 1
                        chap_mp3 = unique_path(chap_mp3)
                        chap_files.append(chap_mp3)
                        cmd = build_ffmpeg_cmd(ffmpeg, m4b, chap_mp3, file_settings, start=start, end=end)
                        chap_duration = max(0.0, end - start)
                        status = self._run_ffmpeg_with_progress(
                            cmd, chap_duration, chap_mp3,
                            base=book_done / book_len, span=chap_duration / book_len,
                        )
                        book_done += chap_duration
                        # _run_ffmpeg_with_progress already classifies 'stopped'
                        # correctly; never downgrade a completed chapter to
                        # 'stopped' (it would get deleted below).
                        if status == "ok":
                            completed_chaps.append(chap_mp3)
                            if self._stop_event.is_set():
                                self._queue.put(("warn",
                                    "  Stop requested after chapter finished — keeping completed file.\n"))
                        elif file_status == "ok":
                            file_status = status
                        if self._stop_event.is_set() and status != "ok":
                            break
                else:
                    cmd = build_ffmpeg_cmd(ffmpeg, m4b, mp3_path, file_settings)
                    file_status = self._run_ffmpeg_with_progress(cmd, duration, mp3_path)

            except FileNotFoundError:
                self._queue.put(("err", "  ffmpeg.exe not found: %s\n" % ffmpeg))
                errors.append((m4b, "ffmpeg.exe not found"))
                break
            except Exception as exc:
                self._queue.put(("err", "  Exception: %s\n" % exc))
                # Count exactly once — the summary block below records the
                # ('conversion failed') entry when file_status == 'error'.
                file_status = "error"
                # Only ever delete our own ".part" file, never a finished MP3.
                partial = mp3_path + ".part" if mp3_path else None
                if not split and partial and os.path.exists(partial):
                    try:
                        os.remove(partial)
                    except OSError as e:
                        self._queue.put(("warn",
                            "  Could not delete partial file: %s\n" % e))
                # Continue with the next file (the bookkeeping below records
                # the failure and advances progress).

            if file_status == "stopped" and chap_files:
                for cf in chap_files:
                    if cf in completed_chaps:
                        continue
                    try:
                        if os.path.exists(cf):
                            os.remove(cf)
                    except OSError as e:
                        self._queue.put(("warn",
                            "  Could not delete partial chapter %s: %s\n"
                            % (os.path.basename(cf), e)))

            if file_status == "ok":
                successes += 1
                self._extract_cover(ffmpeg, m4b, cover_path)
            elif file_status == "protected":
                protected_count += 1
                errors.append((m4b, "DRM/protected"))
            elif file_status == "error":
                errors.append((m4b, "conversion failed"))
            # "stopped" → user-initiated, not counted as error

            if file_status != "stopped":
                self._queue.put(("progress", idx))

        failed = max(0, len(errors) - protected_count)
        self._queue.put(("info", "\n--- Batch complete -------------------------------------------\n"))
        summary = (
            "  Processed : %d\n"
            "  Converted : %d\n"
            "  Protected : %d (skipped)\n"
            "  Failed    : %d\n"
            % (processed, successes, protected_count, failed)
        )
        if skipped_count:
            summary += "  Skipped   : %d (already exist)\n" % skipped_count
        self._queue.put(("info", summary))
        outcome = classify_batch_outcome(
            processed - skipped_count, successes, errors,
            self._stop_event.is_set(),
        )
        if outcome == "issues":
            self._queue.put(("warn", "\nFiles with issues:\n"))
            for path, reason in errors:
                self._queue.put(("err", "  %s\n    (%s)\n" % (path, reason)))
        elif outcome == "ok" and successes == 0:
            self._queue.put(("info", "\nNothing converted — every selected file already has an MP3.\n"))
        elif outcome == "ok":
            self._queue.put(("ok", "\nAll files converted successfully.\n"))
        else:
            self._queue.put(("warn", "\nBatch stopped before all files completed.\n"))
        # NOTE: "done" is now pushed exactly once, by _worker's finally clause.

    # ------------------------------------------------------------------
    def _run_ffmpeg_with_progress(self, cmd, duration, dst, base=0.0, span=1.0):
        """Run ffmpeg, stream output to the detail log, and emit progress.
        dst: final output path. ffmpeg writes "<dst>.part", which is renamed
             only after a verified finish and deleted on stop or failure.
        base, span: share of the book this job covers (split chapters).
        Returns one of: 'ok', 'stopped', 'protected', 'error'.
        """
        t0 = time.time()
        final_dst = dst
        dst = final_dst + ".part"
        cmd = cmd[:-1] + [dst]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        self._current_proc = proc
        self._current_dst  = dst

        def _cleanup_partial_output():
            """Remove the incomplete/corrupt output file for this run, if any."""
            try:
                if dst and os.path.exists(dst):
                    _when_unlocked(os.remove, dst)
            except OSError as e:
                self._queue.put(("warn",
                    "  Could not delete partial output %s: %s\n"
                    % (os.path.basename(dst) if dst else dst, e)))

        def _emit_progress(frac):
            self._queue.put(("file_progress", min(1.0, base + span * frac)))

        out_lines       = []
        last_frac       = 0.0
        dropped_warned  = [False]
        idle_timeout    = 300.0
        last_output     = time.monotonic()
        watchdog_stop   = threading.Event()

        def _watchdog():
            """Daemon idle timer: terminate stalled ffmpeg, then escalate to kill."""
            while not watchdog_stop.wait(1.0):
                if time.monotonic() - last_output < idle_timeout:
                    continue
                self._queue.put((
                    "warn",
                    "  ffmpeg idle for %.0fs with no output — terminating.\n"
                    % idle_timeout,
                ))
                try:
                    proc.terminate()
                except Exception as exc:
                    self._queue.put(("warn", "  Could not terminate ffmpeg: %s\n" % exc))
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        return
                    time.sleep(0.2)
                if proc.poll() is None:
                    try:
                        proc.kill()
                        self._queue.put(("warn", "  Hung ffmpeg process killed.\n"))
                    except Exception as exc:
                        self._queue.put(("warn", "  Could not kill ffmpeg: %s\n" % exc))
                return

        threading.Thread(
            target=_watchdog, name="ffmpeg-idle-watchdog", daemon=True
        ).start()

        try:
            try:
                while True:
                    if self._stop_event.is_set():
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        # fall through: keep draining the pipe so returncode is set
                    line = proc.stdout.readline()
                    last_output = time.monotonic()
                    if not line:
                        break
                    line = line.rstrip("\r\n")
                    if not line:
                        continue
                    out_lines.append(line)
                    if self._queue.qsize() < 500:
                        self._queue.put(("plain", "    " + line + "\n"))
                    elif not dropped_warned[0]:
                        dropped_warned[0] = True
                        self._queue.put(("warn",
                            "  (log backlog — some ffmpeg lines omitted from the detail view)\n"))

                    frac = parse_ffmpeg_time(line, duration)
                    if frac is not None and frac - last_frac >= 0.01:
                        last_frac = frac
                        _emit_progress(frac)
            except Exception as exc:
                self._current_proc = None
                self._current_dst  = None
                # Wait for exit: Windows cannot delete a file ffmpeg still has open.
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                self._queue.put(("err", "  ffmpeg read error: %s\n" % exc))
                _emit_progress(0.0)
                _cleanup_partial_output()
                return "error"

            try:
                proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            self._current_proc = None
            self._current_dst  = None
            elapsed     = time.time() - t0
            stderr_text = "\n".join(out_lines)

            # Check return code FIRST: if ffmpeg completed successfully, keep the
            # output even if a stop-request raced past (the kill signal arrived too
            # late and the output is valid).
            if proc.returncode == 0:
                # A very short chapter is a valid MP3 well under 1 KB.
                min_size = 256 if duration and duration < 1.0 else 1024
                size_ok = os.path.exists(dst) and os.path.getsize(dst) > min_size
                if not size_ok:
                    self._queue.put((
                        "err",
                        "  ERROR: ffmpeg exited 0 but output is empty/header-only: %s\n"
                        % (os.path.basename(dst) if dst else dst),
                    ))
                    _cleanup_partial_output()
                    _emit_progress(0.0)
                    return "error"
                try:
                    _when_unlocked(os.replace, dst, final_dst, timeout=10.0)
                except OSError as exc:
                    self._queue.put(("err", "  ERROR: could not rename finished file: %s\n" % exc))
                    _cleanup_partial_output()
                    _emit_progress(0.0)
                    return "error"
                self._queue.put(("ok", "  Done in %.1fs\n" % elapsed))
                _emit_progress(1.0)
                return "ok"

            if self._stop_event.is_set():
                # Remove the partial output file left by the killed process.
                try:
                    if dst and os.path.exists(dst):
                        _when_unlocked(os.remove, dst)
                        self._queue.put(("warn", "  Stopped — partial file deleted: %s\n" % os.path.basename(dst)))
                    else:
                        self._queue.put(("warn", "  Stopped — no partial file to clean up.\n"))
                except OSError as exc:
                    self._queue.put(("warn", "  Stopped — could not delete partial file: %s\n" % exc))
                _emit_progress(0.0)
                return "stopped"

            if is_likely_protected(stderr_text, (cmd[cmd.index("-i") + 1], dst)):
                self._queue.put((
                    "warn",
                    "  WARNING: Likely DRM-protected — skipped (exit %d, %.1fs)\n"
                    % (proc.returncode, elapsed),
                ))
                _emit_progress(0.0)
                _cleanup_partial_output()
                return "protected"

            self._queue.put((
                "err",
                "  ERROR: ffmpeg failed — exit %d after %.1fs\n" % (proc.returncode, elapsed),
            ))
            _emit_progress(0.0)
            _cleanup_partial_output()
            return "error"
        finally:
            watchdog_stop.set()

    # ------------------------------------------------------------------
    def _extract_cover(self, ffmpeg, m4b, cover_path):
        """Extract cover art as JPEG using ffmpeg (best-effort)."""
        try:
            cmd = [
                ffmpeg, "-y", "-nostdin", "-i", m4b,
                "-an", "-vcodec", "mjpeg", "-frames:v", "1",
                cover_path,
            ]
            r = run_tracked(cmd, self._track_proc, timeout=15)
            if r.returncode == 0:
                self._queue.put(("ok", "  Cover art saved.\n"))
            else:
                if os.path.exists(cover_path):
                    os.remove(cover_path)
                self._queue.put(("warn", "  No cover art found or extraction failed.\n"))
        except subprocess.TimeoutExpired:
            self._queue.put(("warn", "  Cover extraction timed out (15 s).\n"))
            try:
                if os.path.exists(cover_path):
                    os.remove(cover_path)
            except OSError as e:
                self._queue.put(("warn", "  Could not clean up partial cover file: %s\n" % e))
        except Exception as exc:
            self._queue.put(("warn", "  Cover extraction error: %s\n" % exc))
            try:
                if os.path.exists(cover_path):
                    os.remove(cover_path)
            except OSError as e:
                self._queue.put(("warn", "  Could not clean up partial cover file: %s\n" % e))

    # ------------------------------------------------------------------
    def _poll_queue(self):
        done = False
        max_drained = 200
        drained = 0
        try:
            while drained < max_drained:
                msg_type, payload = self._queue.get_nowait()
                drained += 1
                if msg_type == "done":
                    self._status_var.set("Done.")
                    self._batch_running = False
                    self._start_btn.config(state=tk.NORMAL)
                    self._stop_btn.config(state=tk.DISABLED)
                    if self._overall_done >= self._overall_total:
                        self._file_fraction = 1.0
                    else:
                        self._file_fraction = 0.0
                    self._refresh_progressbar()
                    done = True
                    continue   # drain remaining messages before stopping
                elif msg_type == "scan_done":
                    done = True   # set first: a handler error must not keep polling
                    self._on_scan_done(*payload)
                elif msg_type == "status":
                    self._status_var.set(payload)
                elif msg_type == "progress":
                    self._overall_done = payload
                    self._file_fraction = 0.0
                    self._refresh_progressbar()
                elif msg_type == "file_progress":
                    self._file_fraction = payload
                    self._refresh_progressbar()
                elif msg_type == "plain":
                    self._append_detail(payload)
                else:
                    tag_map = {"ok": "ok", "err": "err", "info": "info", "warn": "warn"}
                    self._log_append(payload, tag_map.get(msg_type))
                    self._append_detail(payload)
        except queue.Empty:
            pass
        except Exception as e:
            print(f"Warning: _poll_queue error: {e}", file=sys.stderr)
            self._detail_log.append("UI update error: %s\n" % e)   # visible in Logs…
        if not done:
            if drained >= max_drained:
                # Tick budget reached — come back quickly so backlog drains
                # without starving the Tk event loop.
                self.after(10, self._poll_queue)
            else:
                self.after(100, self._poll_queue)

    # ------------------------------------------------------------------
    def _log_append(self, text, tag=None):
        self._log.config(state=tk.NORMAL)
        if tag:
            self._log.insert(tk.END, text, tag)
        else:
            self._log.insert(tk.END, text)
        self._log.see(tk.END)
        self._log.config(state=tk.DISABLED)


# ---------------------------------------------------------------------------
# Tooltip helper
# ---------------------------------------------------------------------------

class ToolTip:
    """Minimal hover tooltip for Tk widgets."""

    def __init__(self, widget, text):
        self.widget     = widget
        self.text       = text
        self.tipwindow  = None
        widget.bind("<Enter>",   self._show)
        widget.bind("<Leave>",   self._hide)
        widget.bind("<Destroy>", self._hide)

    def _show(self, event=None):
        if self.tipwindow is not None:
            return
        x  = self.widget.winfo_rootx() + 20
        y  = self.widget.winfo_rooty() + self.widget.winfo_height() + 10
        tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry("+%d+%d" % (x, y))
        tk.Label(
            tw,
            text=self.text,
            justify=tk.LEFT,
            background="#ffffe0",
            relief=tk.SOLID,
            borderwidth=1,
            font=("Segoe UI", 8),
        ).pack(ipadx=4, ipady=2)
        self.tipwindow = tw

    def _hide(self, event=None):
        tw = self.tipwindow
        if tw is not None:
            tw.destroy()
            self.tipwindow = None


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    app = ConverterApp()
    app.mainloop()


if __name__ == "__main__":
    main()
