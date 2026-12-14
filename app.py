"""Highlight Clipper - desktop app.

Modes:
  * Find highlights      - auto-picks high-engagement moments
  * Split into parts     - cuts the whole video into parts under a length limit
  * Pick my own clips    - drag on the timeline (with thumbnails) to choose clips yourself
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import tempfile
import threading
import tkinter as tk
import webbrowser
from fractions import Fraction
from tkinter import filedialog, messagebox, simpledialog, ttk

import engine
from engine import Analysis, Highlight, fmt_time, parse_time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
DEFAULTS = {
    "out_dir": os.path.join(os.path.expanduser("~"), "Videos", "Highlights"),
    "n_clips": 5, "min_len": 15, "max_len": 60, "skip_intro": 10,
    "quality": "1080p", "use_comments": True, "audio_mode": "auto",
    "short": False, "short_framing": "Blurred background", "short_captions": True,
    "short_keep": False, "allow_overflow": True,
    "mode": "highlights", "part_preset": "TikTok max - 10 min (600s)", "part_custom": 600,
    "smart_cuts": True, "part_label": True,
    "wm_on": True, "wm_text": "@pbbcollab3.00023", "wm_pos": engine.BELOW_CAPTIONS,
    "wm_size": "Medium",
    "title_text": "", "title_caps": True,
}
CUSTOM = "Custom (seconds)"
MANUAL_TAG = "picked by you"

ACCENT = "#e5484d"
CURVE = "#4f7cff"
CLIP_FILL = "#ffd8d9"
CLIP_SEL = "#ffb3b5"
NEW_FILL = "#c9f2d0"

STRIP_H = 54          # filmstrip thumbnail height (px)
PREVIEW_H = 90        # hover preview height (px)
EDGE_GRAB = 7         # px distance that counts as grabbing a clip edge


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s.update(json.load(f))
    except Exception:
        pass
    return s


def save_settings(s: dict) -> None:
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Highlight Clipper")
        self.geometry("1000x940")
        self.minsize(880, 760)
        self.settings = load_settings()
        self.analysis: Analysis | None = None
        self.q: queue.Queue = queue.Queue()
        self.busy = False

        # visual timeline state
        self.thumb_dir = tempfile.mkdtemp(prefix="hlthumbs_")
        self.sheets: dict[int, tk.PhotoImage] = {}
        self.thumb_cache: dict = {}
        self.thumbs_state = "none"          # none / loading / ready / unavailable
        self.drag = None
        self.hover_x: int | None = None
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))
        style.configure("Treeview", rowheight=28, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        self.option_add("*Font", ("Segoe UI", 10))

        self._build()
        self.after(100, self._poll)
        if not (engine.YTDLP and engine.FFMPEG):
            messagebox.showerror("Missing tools",
                                 "yt-dlp or ffmpeg wasn't found.\n\nInstall with:\n"
                                 "winget install yt-dlp.yt-dlp\nwinget install Gyan.FFmpeg")

    def _on_close(self):
        shutil.rmtree(self.thumb_dir, ignore_errors=True)
        self.destroy()

    # ------------------------------------------------------------------ layout
    def _build(self):
        pad = {"padx": 12, "pady": 6}

        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="YouTube link").pack(side="left")
        self.url = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.url)
        e.pack(side="left", fill="x", expand=True, padx=8)
        e.bind("<Return>", lambda _: self.find())
        e.focus_set()
        ttk.Button(top, text="Paste", command=self._paste).pack(side="left")
        self.find_btn = ttk.Button(top, text="Find highlights", style="Accent.TButton",
                                   command=self.find)
        self.find_btn.pack(side="left", padx=(8, 0))

        # settings
        opt = ttk.LabelFrame(self, text="Settings")
        opt.pack(fill="x", **pad)
        s = self.settings
        self.v_n = tk.IntVar(value=s["n_clips"])
        self.v_min = tk.IntVar(value=s["min_len"])
        self.v_max = tk.IntVar(value=s["max_len"])
        self.v_skip = tk.IntVar(value=s["skip_intro"])
        self.v_q = tk.StringVar(value=s["quality"])
        self.v_com = tk.BooleanVar(value=s["use_comments"])
        self.v_audio = tk.StringVar(value=s["audio_mode"])
        self.v_out = tk.StringVar(value=s["out_dir"])

        # mode switch
        self.v_mode = tk.StringVar(value=s["mode"])
        rm = ttk.Frame(opt)
        rm.pack(fill="x", padx=8, pady=(4, 2))
        ttk.Label(rm, text="Mode", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Radiobutton(rm, text="Find highlights", value="highlights", variable=self.v_mode,
                        command=self._switch_mode).pack(side="left", padx=(10, 6))
        ttk.Radiobutton(rm, text="Split whole video into parts", value="parts",
                        variable=self.v_mode, command=self._switch_mode).pack(side="left", padx=6)
        ttk.Radiobutton(rm, text="Pick my own clips", value="manual",
                        variable=self.v_mode, command=self._switch_mode).pack(side="left", padx=6)
        ttk.Label(rm, text="Quality").pack(side="left", padx=(20, 4))
        ttk.Combobox(rm, textvariable=self.v_q, values=list(engine.QUALITY), state="readonly",
                     width=16).pack(side="left")

        self.mode_box = ttk.Frame(opt)
        self.mode_box.pack(fill="x")

        # --- highlight-mode settings
        self.hl_frame = ttk.Frame(self.mode_box)
        r1 = ttk.Frame(self.hl_frame)
        r1.pack(fill="x", padx=8, pady=4)
        for label, var, lo, hi in (("Clips", self.v_n, 1, 15), ("Min length (s)", self.v_min, 5, 600),
                                   ("Max length (s)", self.v_max, 5, 900),
                                   ("Skip intro (s)", self.v_skip, 0, 600)):
            ttk.Label(r1, text=label).pack(side="left")
            ttk.Spinbox(r1, from_=lo, to=hi, textvariable=var, width=5).pack(side="left", padx=(4, 14))

        self.v_over = tk.BooleanVar(value=s["allow_overflow"])
        r1b = ttk.Frame(self.hl_frame)
        r1b.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Checkbutton(r1b, text="Let long moments run past max length",
                        variable=self.v_over).pack(side="left")
        ttk.Label(r1b, text=f"(so a moment isn't cut short; limit {engine.OVERFLOW_FACTOR}× max length)",
                  foreground="#666").pack(side="left", padx=6)

        # --- split-mode settings
        self.split_frame = ttk.Frame(self.mode_box)
        self.v_preset = tk.StringVar(value=s["part_preset"])
        self.v_custom = tk.IntVar(value=s["part_custom"])
        self.v_smart = tk.BooleanVar(value=s["smart_cuts"])
        self.v_plabel = tk.BooleanVar(value=s["part_label"])
        sp1 = ttk.Frame(self.split_frame)
        sp1.pack(fill="x", padx=8, pady=4)
        ttk.Label(sp1, text="Max part length").pack(side="left")
        ttk.Combobox(sp1, textvariable=self.v_preset, values=list(engine.PART_PRESETS) + [CUSTOM],
                     state="readonly", width=28).pack(side="left", padx=6)
        self.custom_spin = ttk.Spinbox(sp1, from_=10, to=36000, textvariable=self.v_custom, width=7)
        self.custom_spin.pack(side="left")
        ttk.Label(sp1, text="s").pack(side="left", padx=(2, 0))
        self.v_preset.trace_add("write", lambda *_: self._sync_custom())
        self._sync_custom()
        sp2 = ttk.Frame(self.split_frame)
        sp2.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Checkbutton(sp2, text="Cut at pauses in speech (not mid-sentence)",
                        variable=self.v_smart).pack(side="left")
        ttk.Checkbutton(sp2, text="Show “Part X of Y” on vertical videos",
                        variable=self.v_plabel).pack(side="left", padx=14)

        # --- manual-mode settings
        self.manual_frame = ttk.Frame(self.mode_box)
        mf = ttk.Frame(self.manual_frame)
        mf.pack(fill="x", padx=8, pady=4)
        ttk.Label(mf, text="Click Load video, then drag on the timeline to mark a clip. "
                           "Drag a clip's edges to adjust it, or drag its middle to move it. "
                           "Add as many clips as you like.",
                  foreground="#444", wraplength=900, justify="left").pack(side="left")

        self.hl_only = ttk.Frame(opt)        # comment/audio row only applies to highlights
        r2 = ttk.Frame(self.hl_only)
        r2.pack(fill="x", padx=8, pady=4)
        ttk.Checkbutton(r2, text="Use timestamps from comments", variable=self.v_com).pack(side="left")
        ttk.Label(r2, text="   Audio analysis").pack(side="left")
        ttk.Combobox(r2, textvariable=self.v_audio, values=["auto", "always", "never"],
                     state="readonly", width=8).pack(side="left", padx=4)
        ttk.Label(r2, text="(auto = only when there's no replay graph)",
                  foreground="#666").pack(side="left")

        self.v_short = tk.BooleanVar(value=s["short"])
        self.v_frame = tk.StringVar(value=s["short_framing"])
        self.v_caps = tk.BooleanVar(value=s["short_captions"])
        self.v_keep = tk.BooleanVar(value=s["short_keep"])
        rs = self.short_row = ttk.Frame(opt)
        rs.pack(fill="x", padx=8, pady=4)
        ttk.Checkbutton(rs, text="Make vertical (9:16)", variable=self.v_short,
                        command=self._toggle_short).pack(side="left")
        self.short_widgets = [
            ttk.Label(rs, text="   Framing"),
            ttk.Combobox(rs, textvariable=self.v_frame, values=list(engine.SHORT_FRAMING),
                         state="readonly", width=18),
            ttk.Checkbutton(rs, text="Burn in captions", variable=self.v_caps),
            ttk.Checkbutton(rs, text="Also keep horizontal clip", variable=self.v_keep),
        ]
        for wdg in self.short_widgets:
            wdg.pack(side="left", padx=4)

        # headline above the video (vertical only)
        self.v_title = tk.StringVar(value=s["title_text"])
        self.v_tcaps = tk.BooleanVar(value=s["title_caps"])
        rt = ttk.Frame(opt)
        rt.pack(fill="x", padx=8, pady=4)
        ttk.Label(rt, text="Title above video").pack(side="left", padx=(22, 0))
        title_entry = ttk.Entry(rt, textvariable=self.v_title)
        title_entry.pack(side="left", fill="x", expand=True, padx=6)
        caps_chk = ttk.Checkbutton(rt, text="ALL CAPS", variable=self.v_tcaps)
        caps_chk.pack(side="left")
        ttk.Label(rt, text="(vertical only · type | for a new line · each clip can have "
                           "its own via Clip title…)", foreground="#666").pack(side="left", padx=6)
        self.short_widgets += [title_entry, caps_chk]
        self._toggle_short()

        # watermark (applies to every video the app saves, in all modes)
        self.v_wm = tk.BooleanVar(value=s["wm_on"])
        self.v_wm_text = tk.StringVar(value=s["wm_text"])
        self.v_wm_pos = tk.StringVar(value=s["wm_pos"])
        self.v_wm_size = tk.StringVar(value=s["wm_size"])
        rw = ttk.Frame(opt)
        rw.pack(fill="x", padx=8, pady=4)
        ttk.Checkbutton(rw, text="Add watermark", variable=self.v_wm,
                        command=self._toggle_wm).pack(side="left")
        self.wm_widgets = [
            ttk.Entry(rw, textvariable=self.v_wm_text, width=24),
            ttk.Label(rw, text="  Position"),
            ttk.Combobox(rw, textvariable=self.v_wm_pos, values=list(engine.WATERMARK_POS),
                         state="readonly", width=22),
            ttk.Label(rw, text="  Size"),
            ttk.Combobox(rw, textvariable=self.v_wm_size, values=list(engine.WATERMARK_SIZE),
                         state="readonly", width=8),
        ]
        for wdg in self.wm_widgets:
            wdg.pack(side="left", padx=4)
        self._toggle_wm()

        r3 = ttk.Frame(opt)
        r3.pack(fill="x", padx=8, pady=(4, 8))
        ttk.Label(r3, text="Save clips to").pack(side="left")
        ttk.Entry(r3, textvariable=self.v_out).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(r3, text="Browse…", command=self._browse).pack(side="left")

        # title + visual timeline
        self.title_lbl = ttk.Label(self, text="Paste a YouTube link to start.",
                                   font=("Segoe UI", 12, "bold"))
        self.title_lbl.pack(fill="x", padx=12, pady=(8, 0))
        self.canvas = tk.Canvas(self, height=200, bg="white", highlightthickness=1,
                                highlightbackground="#ddd", cursor="crosshair")
        self.canvas.pack(fill="x", padx=12, pady=(6, 2))
        self.canvas.bind("<Configure>", lambda _: self._draw())
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", self._unhover)

        # selected-clip fine tuning
        ed = ttk.Frame(self)
        ed.pack(fill="x", padx=12, pady=(0, 4))
        self.sel_lbl = ttk.Label(ed, text="No clip selected", width=34)
        self.sel_lbl.pack(side="left")
        ttk.Label(ed, text="Start").pack(side="left", padx=(6, 2))
        ttk.Button(ed, text="−1s", width=4, command=lambda: self._nudge("start", -1)).pack(side="left")
        ttk.Button(ed, text="+1s", width=4, command=lambda: self._nudge("start", 1)).pack(side="left")
        ttk.Label(ed, text="End").pack(side="left", padx=(12, 2))
        ttk.Button(ed, text="−1s", width=4, command=lambda: self._nudge("end", -1)).pack(side="left")
        ttk.Button(ed, text="+1s", width=4, command=lambda: self._nudge("end", 1)).pack(side="left")
        ttk.Button(ed, text="Remove clip", command=self._remove_clip).pack(side="left", padx=(12, 4))
        ttk.Button(ed, text="Clip title…", command=self._clip_title).pack(side="left", padx=4)
        self.hover_lbl = ttk.Label(ed, text="", foreground="#666")
        self.hover_lbl.pack(side="right")

        # table
        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True, padx=12)
        cols = ("use", "n", "start", "end", "len", "score", "why")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse")
        for c, label, w, anchor in (("use", "✓", 40, "center"), ("n", "#", 90, "center"),
                                    ("start", "Start", 80, "center"), ("end", "End", 80, "center"),
                                    ("len", "Length", 70, "center"), ("score", "Score", 70, "center"),
                                    ("why", "Why it was picked", 400, "w")):
            self.tree.heading(c, text=label)
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == "why"))
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<Button-1>", self._tree_click)
        self.tree.bind("<Double-1>", self._edit_times)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self._on_select())
        self.tree.bind("<Delete>", lambda _: self._remove_clip())

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=12, pady=8)
        ttk.Button(btns, text="▶ Preview on YouTube", command=self._preview).pack(side="left")
        ttk.Button(btns, text="Edit times…", command=self._edit_times).pack(side="left", padx=6)
        ttk.Button(btns, text="Select all", command=lambda: self._set_all(True)).pack(side="left")
        ttk.Button(btns, text="Select none", command=lambda: self._set_all(False)).pack(side="left", padx=6)
        self.dl_btn = ttk.Button(btns, text="Download selected clips", style="Accent.TButton",
                                 command=self.download)
        self.dl_btn.pack(side="right")
        ttk.Button(btns, text="Open folder", command=self._open_folder).pack(side="right", padx=6)

        bottom = ttk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=(0, 10))
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.progress.pack(fill="x")
        self.status = ttk.Label(bottom, text="Ready.", foreground="#555")
        self.status.pack(fill="x", pady=(4, 0))
        self._switch_mode()

    # ------------------------------------------------------------------ helpers
    def _switch_mode(self):
        mode = self.v_mode.get()
        for f in (self.hl_frame, self.split_frame, self.manual_frame, self.hl_only):
            f.pack_forget()
        if mode == "parts":
            self.split_frame.pack(fill="x")
        elif mode == "manual":
            self.manual_frame.pack(fill="x")
        else:
            self.hl_frame.pack(fill="x")
            self.hl_only.pack(fill="x", before=self.short_row)
        self.find_btn.configure(text={"parts": "Plan parts", "manual": "Load video"}
                                .get(mode, "Find highlights"))
        self.dl_btn.configure(text="Download selected parts" if mode == "parts"
                              else "Download selected clips")
        self.tree.heading("why", text={"parts": "Cut", "manual": "Notes"}
                          .get(mode, "Why it was picked"))
        self.tree.heading("score", text="Score" if mode == "highlights" else "")
        if self.analysis and self.analysis.mode != mode:
            if mode == "manual" and self.analysis.mode == "highlights":
                # keep the loaded video: auto picks stay as a starting point to adjust
                self.analysis.mode = "manual"
            else:
                # results from the other mode no longer match the buttons
                self.analysis = None
                self._reset_thumbs()
            self._refresh_rows()
            self._draw()

    def _sync_custom(self):
        custom = self.v_preset.get() == CUSTOM
        self.custom_spin.configure(state="normal" if custom else "disabled")
        if not custom:
            self.v_custom.set(engine.PART_PRESETS.get(self.v_preset.get(), 600))

    def _part_len(self) -> int:
        try:
            v = int(self.v_custom.get())
        except (tk.TclError, ValueError):
            raise ValueError("Part length must be a whole number of seconds.")
        if v < 10:
            raise ValueError("Part length must be at least 10 seconds.")
        return v

    def _paste(self):
        try:
            self.url.set(self.clipboard_get().strip())
        except tk.TclError:
            pass

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.v_out.get() or os.path.expanduser("~"))
        if d:
            self.v_out.set(d)

    def _toggle_short(self):
        state = "normal" if self.v_short.get() else "disabled"
        for wdg in self.short_widgets:
            if isinstance(wdg, ttk.Combobox):
                wdg.configure(state="readonly" if state == "normal" else "disabled")
            elif not isinstance(wdg, ttk.Label):
                wdg.configure(state=state)

    def _toggle_wm(self):
        on = self.v_wm.get()
        for wdg in self.wm_widgets:
            if isinstance(wdg, ttk.Combobox):
                wdg.configure(state="readonly" if on else "disabled")
            elif isinstance(wdg, ttk.Entry):
                wdg.configure(state="normal" if on else "disabled")

    def _open_folder(self):
        d = self.v_out.get()
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def _collect_settings(self) -> dict:
        try:
            s = {"n_clips": int(self.v_n.get()), "min_len": int(self.v_min.get()),
                 "max_len": int(self.v_max.get()), "skip_intro": int(self.v_skip.get())}
        except (tk.TclError, ValueError):
            raise ValueError("Clip settings must be whole numbers.")
        if s["min_len"] > s["max_len"]:
            raise ValueError("Min length can't be bigger than max length.")
        s.update(quality=self.v_q.get(), use_comments=bool(self.v_com.get()),
                 audio_mode=self.v_audio.get(), out_dir=self.v_out.get(),
                 short=bool(self.v_short.get()), short_framing=self.v_frame.get(),
                 short_captions=bool(self.v_caps.get()), short_keep=bool(self.v_keep.get()),
                 allow_overflow=bool(self.v_over.get()), mode=self.v_mode.get(),
                 part_preset=self.v_preset.get(), part_custom=self._part_len(),
                 smart_cuts=bool(self.v_smart.get()), part_label=bool(self.v_plabel.get()),
                 wm_on=bool(self.v_wm.get()), wm_text=self.v_wm_text.get().strip(),
                 wm_pos=self.v_wm_pos.get(), wm_size=self.v_wm_size.get(),
                 title_text=self.v_title.get().strip(), title_caps=bool(self.v_tcaps.get()))
        if s["wm_on"] and not s["wm_text"]:
            raise ValueError("Type the watermark text, or untick Add watermark.")
        self.settings.update(s)
        save_settings(self.settings)
        return s

    def _set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.find_btn.configure(state=state)
        self.dl_btn.configure(state=state)
        if busy:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "status":
                    self.status.configure(text=payload)
                elif kind == "progress":
                    if str(self.progress.cget("mode")) != "determinate":
                        self.progress.stop()
                        self.progress.configure(mode="determinate")
                    self.progress.configure(value=payload)
                elif kind == "analysis":
                    self._show_analysis(payload)
                elif kind == "thumbs":
                    self._thumbs_ready(*payload)
                elif kind == "error":
                    self._set_busy(False)
                    self.status.configure(text="Error: " + payload.splitlines()[0][:150])
                    messagebox.showerror("Something went wrong", payload)
                elif kind == "done":
                    self._set_busy(False)
                    self.status.configure(text=payload)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # ------------------------------------------------------------------ analyze
    def find(self):
        if self.busy:
            return
        url = self.url.get().strip()
        if not url:
            messagebox.showinfo("Highlight Clipper", "Paste a YouTube video link first.")
            return
        try:
            s = self._collect_settings()
        except ValueError as e:
            messagebox.showerror("Settings", str(e))
            return
        self._set_busy(True)
        self.tree.delete(*self.tree.get_children())
        self.analysis = None
        self._reset_thumbs()
        self._draw()

        def work():
            try:
                log = lambda m: self.q.put(("status", m))
                if s["mode"] == "parts":
                    a = engine.plan_parts(url, s["part_custom"], s["smart_cuts"], log)
                    self.q.put(("analysis", a))
                    self.q.put(("done", " ".join(a.notes)))
                    return
                if s["mode"] == "manual":
                    a = engine.load_video(url, log)
                    self.q.put(("analysis", a))
                    self.q.put(("done", " ".join(a.notes)))
                    return
                a = engine.analyze(url, s["n_clips"], s["min_len"], s["max_len"], s["use_comments"],
                                   s["audio_mode"], s["skip_intro"], log=log,
                                   allow_overflow=s["allow_overflow"])
                self.q.put(("analysis", a))
                self.q.put(("done", f"Found {len(a.highlights)} highlights. " + " ".join(a.notes)))
            except Exception as e:
                self.q.put(("error", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _show_analysis(self, a: Analysis):
        self.analysis = a
        self.title_lbl.configure(text=f"{a.title}   ({fmt_time(a.duration)})")
        self._refresh_rows()
        kids = self.tree.get_children()
        if kids:
            self.tree.selection_set(kids[0])
        self._load_thumbs(a)
        self._draw()
        self._on_select()

    def _refresh_rows(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        if not self.analysis:
            self._on_select()
            return
        mode = self.analysis.mode
        for i, h in enumerate(self.analysis.highlights):
            if mode == "parts":
                score = ""
            elif MANUAL_TAG in h.reasons:
                score = "you" if mode == "highlights" else ""
            else:
                score = int(h.score)
            self.tree.insert("", "end", iid=str(i), values=(
                "☑" if h.selected else "☐", h.label or i + 1, fmt_time(h.start), fmt_time(h.end),
                fmt_time(h.length) if mode == "parts" else f"{int(round(h.length))}s",
                score, (f"title: “{h.title}”  ·  " if h.title else "") + ", ".join(h.reasons)))
        if sel and self.tree.exists(sel[0]):
            self.tree.selection_set(sel[0])
        self._on_select()

    def _current(self):
        sel = self.tree.selection()
        if not sel or not self.analysis:
            return None, None
        i = int(sel[0])
        if i >= len(self.analysis.highlights):
            return None, None
        return i, self.analysis.highlights[i]

    def _select(self, i: int | None):
        if i is None:
            self.tree.selection_remove(self.tree.selection())
        elif self.tree.exists(str(i)):
            self.tree.selection_set(str(i))
            self.tree.see(str(i))
        self._on_select()

    def _on_select(self):
        i, h = self._current()
        if h is None:
            self.sel_lbl.configure(text="No clip selected")
        else:
            name = h.label or f"Clip {i + 1}"
            self.sel_lbl.configure(
                text=f"{name}: {fmt_time(h.start)} – {fmt_time(h.end)}  ({int(round(h.length))}s)")
        self._draw()

    def _tree_click(self, event):
        if self.tree.identify_column(event.x) == "#1":
            row = self.tree.identify_row(event.y)
            if row and self.analysis:
                h = self.analysis.highlights[int(row)]
                h.selected = not h.selected
                self._refresh_rows()
                self._draw()
                return "break"

    def _set_all(self, value: bool):
        if self.analysis:
            for h in self.analysis.highlights:
                h.selected = value
            self._refresh_rows()
            self._draw()

    def _preview(self):
        i, h = self._current()
        if h is None:
            return
        webbrowser.open(f"https://www.youtube.com/watch?v={self.analysis.video_id}&t={int(h.start)}s")

    def _check_times(self, start: float, end: float, quiet: bool = False) -> bool:
        """Shared validation for typed, nudged and dragged times."""
        if not (0 <= start < end <= self.analysis.duration):
            if not quiet:
                messagebox.showerror("Edit clip", "End must be after start and within the video.")
            return False
        if self.analysis.mode == "parts":
            try:
                limit = self._part_len()
            except ValueError:
                limit = None
            if limit and end - start > limit:
                if not quiet:
                    messagebox.showerror("Edit part", f"That part would be {fmt_time(end - start)}, "
                                         f"longer than the {fmt_time(limit)} limit.")
                return False
        return True

    def _mark_edited(self, h: Highlight):
        if MANUAL_TAG not in h.reasons and "edited" not in h.reasons:
            h.reasons.append("edited")

    def _edit_times(self, _event=None):
        i, h = self._current()
        if h is None:
            return
        a = simpledialog.askstring("Edit clip", "Start time (m:ss or h:mm:ss):",
                                   initialvalue=fmt_time(h.start), parent=self)
        if a is None:
            return
        b = simpledialog.askstring("Edit clip", "End time (m:ss or h:mm:ss):",
                                   initialvalue=fmt_time(h.end), parent=self)
        if b is None:
            return
        try:
            start, end = parse_time(a), parse_time(b)
        except ValueError:
            messagebox.showerror("Edit clip", "Use a format like 3:42 or 1:03:42.")
            return
        if not self._check_times(start, end):
            return
        h.start, h.end = start, end
        self._mark_edited(h)
        self._refresh_rows()
        self._draw()

    def _nudge(self, which: str, delta: float):
        i, h = self._current()
        if h is None:
            return
        start, end = h.start, h.end
        if which == "start":
            start = max(0.0, start + delta)
        else:
            end = min(float(self.analysis.duration), end + delta)
        if end - start < 1 or not self._check_times(start, end, quiet=True):
            self.bell()
            return
        h.start, h.end = start, end
        self._mark_edited(h)
        self._refresh_rows()

    def _clip_title(self):
        i, h = self._current()
        if h is None:
            messagebox.showinfo("Clip title", "Select a clip first.")
            return
        t = simpledialog.askstring(
            "Clip title",
            "Title shown above this clip on vertical videos.\n"
            "Leave empty to use the default from Settings. Type | for a new line.",
            initialvalue=h.title or "", parent=self)
        if t is None:
            return
        h.title = t.strip() or None
        self._refresh_rows()

    def _remove_clip(self):
        i, h = self._current()
        if h is None:
            return
        del self.analysis.highlights[i]
        self._refresh_rows()
        n = len(self.analysis.highlights)
        self._select(min(i, n - 1) if n else None)

    # ------------------------------------------------------------------ thumbnails
    def _reset_thumbs(self):
        self.sheets.clear()
        self.thumb_cache.clear()
        self.thumbs_state = "none"

    def _load_thumbs(self, a: Analysis):
        self._reset_thumbs()
        if not a.storyboard:
            self.thumbs_state = "unavailable"
            return
        self.thumbs_state = "loading"
        dest = os.path.join(self.thumb_dir, a.video_id or "video")

        def work():
            try:
                paths = engine.download_storyboard(a.storyboard, dest)
            except Exception:
                paths = []
            self.q.put(("thumbs", (a, paths)))

        threading.Thread(target=work, daemon=True).start()

    def _thumbs_ready(self, a: Analysis, paths: list):
        if a is not self.analysis:
            return                      # a different video was loaded meanwhile
        for i, p in enumerate(paths):
            if p:
                try:
                    self.sheets[i] = tk.PhotoImage(file=p)
                except tk.TclError:
                    pass
        self.thumbs_state = "ready" if self.sheets else "unavailable"
        self._draw()

    def _thumb(self, t: float, height: int) -> tk.PhotoImage | None:
        a = self.analysis
        sb = a.storyboard if a else None
        if not sb or self.thumbs_state != "ready":
            return None
        sheet_i, x0, y0 = engine.storyboard_cell(sb, t)
        key = (sheet_i, x0, y0, height)
        if key in self.thumb_cache:
            return self.thumb_cache[key]
        sheet = self.sheets.get(sheet_i)
        if sheet is None or x0 + sb["width"] > sheet.width() or y0 + sb["height"] > sheet.height():
            return None
        tile = tk.PhotoImage(width=sb["width"], height=sb["height"])
        tile.tk.call(tile, "copy", sheet, "-from", x0, y0, x0 + sb["width"], y0 + sb["height"],
                     "-to", 0, 0)
        f = Fraction(height, sb["height"]).limit_denominator(6)
        img = tile
        if f.numerator != 1:
            img = img.zoom(f.numerator)
        if f.denominator != 1:
            img = img.subsample(f.denominator)
        if len(self.thumb_cache) > 400:
            self.thumb_cache.clear()
        self.thumb_cache[key] = img
        return img

    # ------------------------------------------------------------------ timeline drawing
    def _geom(self):
        w, hgt = self.canvas.winfo_width(), self.canvas.winfo_height()
        left, right = 6, w - 6
        strip_bot = hgt - 20
        strip_top = strip_bot - STRIP_H
        graph_top, graph_bot = 8, strip_top - 6
        return left, right, graph_top, graph_bot, strip_top, strip_bot

    def _x(self, t: float) -> float:
        left, right, *_ = self._geom()
        return left + (right - left) * t / max(1, self.analysis.duration)

    def _t(self, x: float) -> float:
        left, right, *_ = self._geom()
        t = (x - left) / max(1, right - left) * self.analysis.duration
        return min(max(0.0, t), float(self.analysis.duration))

    def _draw(self):
        c = self.canvas
        c.delete("all")
        w, hgt = c.winfo_width(), c.winfo_height()
        a = self.analysis
        if not a or w < 40:
            msg = ("Paste a link and click Load video, then drag here to pick clips"
                   if self.v_mode.get() == "manual" else "Engagement graph appears here")
            c.create_text(w // 2, hgt // 2, text=msg, fill="#aaa", font=("Segoe UI", 10))
            return
        left, right, gtop, gbot, stop, sbot = self._geom()
        x = self._x
        _, cur = self._current()

        # filmstrip
        c.create_rectangle(left, stop, right, sbot, fill="#f3f3f3", outline="")
        if self.thumbs_state == "ready":
            sb = a.storyboard
            tw = max(20, round(sb["width"] * STRIP_H / sb["height"]))
            n = max(1, int((right - left) // tw))
            cell = (right - left) / n
            for k in range(n):
                img = self._thumb((k + 0.5) / n * a.duration, STRIP_H)
                if img:
                    c.create_image(left + k * cell + cell / 2, stop, image=img, anchor="n")
        else:
            txt = {"loading": "Loading thumbnails…", "unavailable": "No thumbnails for this video"}
            c.create_text((left + right) / 2, (stop + sbot) / 2, text=txt.get(self.thumbs_state, ""),
                          fill="#999", font=("Segoe UI", 9))

        # clips
        for i, hl in enumerate(a.highlights):
            is_cur = hl is cur
            fill = CLIP_SEL if is_cur else CLIP_FILL
            if not hl.selected:
                fill = "#eeeeee"
            x0, x1 = x(hl.start), x(hl.end)
            c.create_rectangle(x0, gtop, x1, gbot, fill=fill, outline="")
            c.create_text((x0 + x1) / 2, gtop + 9, text=str(i + 1),
                          fill=ACCENT, font=("Segoe UI", 9, "bold"))
            colour = ACCENT if is_cur else ("#f08a8d" if hl.selected else "#bbbbbb")
            c.create_rectangle(x0, stop, x1, sbot, outline=colour, width=3 if is_cur else 2)
            if is_cur and a.mode != "parts":
                for ex in (x0, x1):           # grab handles
                    c.create_rectangle(ex - 3, gtop, ex + 3, sbot, fill=ACCENT, outline="")

        # clip being drawn
        if self.drag and self.drag[0] == "new":
            t0, t1 = sorted((self.drag[1], self.drag[2]))
            c.create_rectangle(x(t0), gtop, x(t1), gbot, fill=NEW_FILL, outline="")
            c.create_rectangle(x(t0), stop, x(t1), sbot, outline="#2f9e44", width=3)
            c.create_text((x(t0) + x(t1)) / 2, gtop + 9, fill="#2f9e44",
                          font=("Segoe UI", 9, "bold"),
                          text=f"{fmt_time(t0)} – {fmt_time(t1)} ({int(round(t1 - t0))}s)")

        # engagement curve
        n = len(a.curve)
        if any(a.curve):
            step = max(1, n // max(1, int(right - left)))
            pts = []
            for s in range(0, n, step):
                pts += [x(s), gbot - (gbot - gtop - 16) * a.curve[s]]
            if len(pts) >= 4:
                c.create_line(*pts, fill=CURVE, width=2, smooth=True)
        c.create_line(left, gbot, right, gbot, fill="#ccc")
        for k in range(0, 6):
            t = a.duration * k / 5
            c.create_text(x(t), sbot + 10, text=fmt_time(t), fill="#888", font=("Segoe UI", 8),
                          anchor="n" if 0 < k < 5 else ("nw" if k == 0 else "ne"))

        # hover line + big preview frame
        if self.hover_x is not None and left <= self.hover_x <= right:
            hx = self.hover_x
            t = self._t(hx)
            c.create_line(hx, gtop, hx, sbot, fill="#333", dash=(3, 2))
            img = self._thumb(t, PREVIEW_H)
            label_y = gtop + 2
            if img:
                iw = img.width()
                px = min(max(hx - iw / 2, left), right - iw)
                py = gtop
                c.create_rectangle(px - 2, py - 2, px + iw + 2, py + img.height() + 18,
                                   fill="white", outline="#999")
                c.create_image(px, py, image=img, anchor="nw")
                c.create_text(px + iw / 2, py + img.height() + 8, text=fmt_time(t),
                              font=("Segoe UI", 9, "bold"))
            else:
                c.create_text(min(max(hx, left + 25), right - 25), label_y, text=fmt_time(t),
                              anchor="n", font=("Segoe UI", 9, "bold"))

    # ------------------------------------------------------------------ timeline mouse
    def _clip_at(self, xpos: float):
        """(index, part) under the mouse: part is 'start', 'end' or 'body'."""
        a = self.analysis
        _, cur = self._current()
        order = sorted(range(len(a.highlights)), key=lambda i: a.highlights[i] is not cur)
        if a.mode != "parts":
            for i in order:
                hl = a.highlights[i]
                if abs(xpos - self._x(hl.start)) <= EDGE_GRAB:
                    return i, "start"
                if abs(xpos - self._x(hl.end)) <= EDGE_GRAB:
                    return i, "end"
        for i in order:
            hl = a.highlights[i]
            if self._x(hl.start) <= xpos <= self._x(hl.end):
                return i, "body"
        return None, None

    def _press(self, e):
        if not self.analysis or self.busy:
            return
        self.canvas.focus_set()
        t = round(self._t(e.x) * 2) / 2              # half-second steps, same as dragging
        i, part = self._clip_at(e.x)
        if i is not None:
            self._select(i)
            hl = self.analysis.highlights[i]
            if self.analysis.mode == "parts":
                self.drag = None              # parts: click selects only
            elif part == "body":
                self.drag = ["move", i, t, hl.start, hl.end, e.x]
            else:
                self.drag = [part, i]
        elif self.analysis.mode != "parts":
            self.drag = ["new", t, t, e.x]
        self._draw()

    def _motion(self, e):
        self.hover_x = e.x
        if not self.drag or not self.analysis:
            self._draw()
            return
        a = self.analysis
        t = round(self._t(e.x) * 2) / 2              # half-second steps while dragging
        kind = self.drag[0]
        if kind == "new":
            self.drag[2] = t
        elif kind in ("start", "end"):
            hl = a.highlights[self.drag[1]]
            if kind == "start":
                hl.start = min(t, hl.end - 1)
            else:
                hl.end = max(t, hl.start + 1)
            self._mark_edited(hl)
        elif kind == "move":
            _, i, t0, s0, e0, x0 = self.drag
            if abs(e.x - x0) < 4:
                return
            hl = a.highlights[i]
            length = e0 - s0
            ns = round(min(max(0.0, s0 + (self._t(e.x) - t0)), a.duration - length) * 2) / 2
            hl.start, hl.end = ns, ns + length
            self._mark_edited(hl)
        self.hover_lbl.configure(text=f"at {fmt_time(t)}")
        self._on_select()

    def _release(self, e):
        d, self.drag = self.drag, None
        if not d or not self.analysis:
            return
        a = self.analysis
        if d[0] == "new":
            t0, t1 = sorted((d[1], d[2]))
            if abs(e.x - d[3]) < 4 or t1 - t0 < 1:
                self._draw()                     # just a click on empty space
                return
            hl = Highlight(t0, t1, 0, [MANUAL_TAG])
            a.highlights.append(hl)
            a.highlights.sort(key=lambda h: h.start)
            self._refresh_rows()
            self._select(a.highlights.index(hl))
            self.status.configure(text=f"Added clip {fmt_time(t0)} – {fmt_time(t1)}. "
                                       "Drag its edges to fine-tune.")
        else:
            cur = a.highlights[d[1]]
            a.highlights.sort(key=lambda h: h.start)
            self._refresh_rows()
            self._select(a.highlights.index(cur))

    def _hover(self, e):
        if not self.analysis:
            return
        self.hover_x = e.x
        i, part = self._clip_at(e.x)
        self.canvas.configure(cursor="sb_h_double_arrow" if part in ("start", "end")
                              else "fleur" if part == "body" and self.analysis.mode != "parts"
                              else "crosshair")
        self.hover_lbl.configure(text=f"at {fmt_time(self._t(e.x))}")
        self._draw()

    def _unhover(self, _e):
        self.hover_x = None
        self.hover_lbl.configure(text="")
        self._draw()

    # ------------------------------------------------------------------ download
    def download(self):
        if self.busy or not self.analysis:
            return
        picks = [(i, h) for i, h in enumerate(self.analysis.highlights) if h.selected]
        if not picks:
            msg = ("Drag on the timeline to mark a clip first." if not self.analysis.highlights
                   else "Tick at least one clip (click the ☐ box).")
            messagebox.showinfo("Highlight Clipper", msg)
            return
        try:
            s = self._collect_settings()
        except ValueError as e:
            messagebox.showerror("Settings", str(e))
            return
        a = self.analysis
        wm = ({"text": s["wm_text"], "pos": s["wm_pos"], "size": s["wm_size"]}
              if s["wm_on"] else None)
        self._set_busy(True)

        def work():
            saved, failed = [], []
            for k, (i, h) in enumerate(picks):
                label = f"{h.label or f'Clip {i + 1}'} ({k + 1}/{len(picks)})"
                self.q.put(("status", f"{label}: downloading {fmt_time(h.start)}–{fmt_time(h.end)}…"))

                def prog(pct, _line, k=k):
                    self.q.put(("progress", (k + pct / 100) / len(picks) * 100))

                try:
                    if s["short"]:
                        saved += engine.export_short(
                            a, h, i + 1, s["out_dir"], s["quality"], s["short_framing"],
                            s["short_captions"], s["short_keep"], prog,
                            log=lambda m, label=label: self.q.put(("status", f"{label}: {m}")),
                            show_label=s["part_label"], watermark=wm,
                            title=s["title_text"], title_caps=s["title_caps"])
                    else:
                        saved.append(engine.export_clip(
                            a, h, i + 1, s["out_dir"], s["quality"], wm, prog,
                            log=lambda m, label=label: self.q.put(("status", f"{label}: {m}"))))
                except Exception as e:
                    failed.append(f"{h.label or f'Clip {i + 1}'}: {e}")
            if failed:
                self.q.put(("error", "Some clips failed:\n\n" + "\n\n".join(failed)))
            self.q.put(("done", f"Saved {len(saved)} file(s) to {s['out_dir']}"))

        threading.Thread(target=work, daemon=True).start()


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()
