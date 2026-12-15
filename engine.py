"""Highlight detection + clip downloading for YouTube videos.

Signals (combined per second of video):
  1. YouTube "Most replayed" heatmap   (weight 1.0) - from yt-dlp metadata
  2. Timestamps mentioned in comments  (weight 0.6) - e.g. "3:42 lol"
  3. Audio loudness spikes             (weight 0.4) - fallback when no heatmap
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from array import array
from dataclasses import dataclass, field

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# --------------------------------------------------------------------------- tools
def find_tool(name: str) -> str | None:
    p = shutil.which(name)
    if p:
        return p
    # winget installs land here; PATH may not be refreshed for the running app
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    hits = glob.glob(os.path.join(base, "**", name + ".exe"), recursive=True)
    return hits[0] if hits else None


YTDLP = find_tool("yt-dlp")
FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def _run(args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=CREATE_NO_WINDOW, **kw)


# --------------------------------------------------------------------------- data
@dataclass
class Highlight:
    start: float
    end: float
    score: float              # 0..100
    reasons: list[str] = field(default_factory=list)
    selected: bool = True
    label: str | None = None       # e.g. "Part 3 of 7" - used for file names and on-screen tag
    title: str | None = None       # per-clip headline above the video (overrides the default)

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class Analysis:
    url: str
    video_id: str
    title: str
    duration: int
    curve: list[float]                     # combined score per second, 0..1
    sources: dict[str, list[float]]        # per-signal curves, 0..1
    highlights: list[Highlight]
    notes: list[str]
    caption_lang: str | None = None
    caption_words: list | None = None      # cached [(start_s, end_s, word)]
    mode: str = "highlights"               # or "parts" / "manual"
    storyboard: dict | None = None         # thumbnail-sheet info for the visual timeline
    comment_times: list = field(default_factory=list)   # [(second, comments mentioning it)], by time


def fmt_time(t: float) -> str:
    t = int(round(t))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str) -> float:
    parts = [float(p) for p in text.strip().split(":")]
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


# --------------------------------------------------------------------------- signals
def fetch_info(url: str, comments: bool, max_comments: int = 400) -> dict:
    if not YTDLP:
        raise RuntimeError("yt-dlp was not found. Reinstall it with: winget install yt-dlp.yt-dlp")
    args = [YTDLP, "-J", "--no-playlist", "--no-warnings", url]
    if comments:
        args[1:1] = ["--write-comments", "--extractor-args",
                     f"youtube:max_comments={max_comments},all,100,0;comment_sort=top"]
    r = _run(args, timeout=600)
    if r.returncode != 0 or not r.stdout.strip():
        err = (r.stderr or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else "yt-dlp could not read that link.")
    return json.loads(r.stdout)


def _normalize(xs: list[float]) -> list[float]:
    hi = max(xs) if xs else 0
    return [x / hi for x in xs] if hi > 0 else [0.0] * len(xs)


def _smooth(xs: list[float], sigma: float) -> list[float]:
    if sigma <= 0 or not xs:
        return xs[:]
    r = int(sigma * 3)
    k = [math.exp(-(i * i) / (2 * sigma * sigma)) for i in range(-r, r + 1)]
    n = len(xs)
    out = [0.0] * n
    for i in range(n):
        acc = wsum = 0.0
        for j, w in enumerate(k):
            idx = i + j - r
            if 0 <= idx < n:
                acc += xs[idx] * w
                wsum += w
        out[i] = acc / wsum if wsum else 0.0
    return out


def heatmap_curve(info: dict, duration: int) -> list[float] | None:
    hm = info.get("heatmap")
    if not hm:
        return None
    curve = [0.0] * duration
    for seg in hm:
        a, b = int(seg["start_time"]), max(int(seg["start_time"]) + 1, int(math.ceil(seg["end_time"])))
        for s in range(a, min(b, duration)):
            curve[s] = max(curve[s], float(seg["value"]))
    return _normalize(_smooth(curve, 2))


_TS = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?![\d:])")


def comment_mentions(info: dict, duration: int) -> list[tuple[int, int]]:
    """Every timestamp viewers wrote in the comments: [(second, how many comments)], by time."""
    counts: dict[int, int] = {}
    for c in info.get("comments") or []:
        seen = set()
        for m in _TS.finditer(c.get("text") or ""):
            h, mi, s = m.groups()
            t = int(h or 0) * 3600 + int(mi) * 60 + int(s)
            if int(s) < 60 and t < duration and t not in seen:
                seen.add(t)
                counts[t] = counts.get(t, 0) + 1
    return sorted(counts.items())


def comment_curve(info: dict, duration: int) -> tuple[list[float] | None, int]:
    comments = info.get("comments") or []
    hist = [0.0] * duration
    hits = 0
    for c in comments:
        text = c.get("text") or ""
        likes = c.get("like_count") or 0
        seen = set()
        for m in _TS.finditer(text):
            h, mi, s = m.groups()
            if int(s) >= 60:
                continue
            t = int(h or 0) * 3600 + int(mi) * 60 + int(s)
            if t >= duration or t in seen:
                continue
            seen.add(t)
            hist[t] += 1.0 + math.log1p(likes)
            hits += 1
    if hits < 2:
        return None, hits
    return _normalize(_smooth(hist, 8)), hits


def audio_curve(url: str, duration: int, log=lambda m: None) -> list[float] | None:
    if not (YTDLP and FFMPEG):
        return None
    with tempfile.TemporaryDirectory(prefix="hlclip_") as tmp:
        log("Downloading low-quality audio for loudness analysis…")
        r = _run([YTDLP, "--no-playlist", "--no-warnings", "-f", "worstaudio/worst",
                  "-o", os.path.join(tmp, "a.%(ext)s"), url], timeout=1800)
        files = glob.glob(os.path.join(tmp, "a.*"))
        if r.returncode != 0 or not files:
            return None
        rate = 4000
        p = subprocess.run([FFMPEG, "-v", "error", "-i", files[0], "-ac", "1", "-ar", str(rate),
                            "-f", "s16le", "-"], capture_output=True, creationflags=CREATE_NO_WINDOW)
        pcm = array("h")
        pcm.frombytes(p.stdout[: len(p.stdout) // 2 * 2])
    rms = []
    for s in range(duration):
        chunk = pcm[s * rate:(s + 1) * rate]
        if not chunk:
            rms.append(0.0)
            continue
        rms.append(math.sqrt(sum(x * x for x in chunk[::4]) / len(chunk[::4])))
    if not any(rms):
        return None
    # loudness relative to the local surroundings (spikes, not just "loud overall")
    baseline = _smooth(rms, 45)
    rel = [max(0.0, a - b) for a, b in zip(rms, baseline)]
    return _normalize(_smooth(rel, 3))


# --------------------------------------------------------------------------- peaks
OVERFLOW_FACTOR = 3   # safety ceiling when clips may run past max length


def _moment_bounds(curve: list[float], peak: int, pv: float, base: float,
                   min_len: int, cap: int) -> tuple[int, int]:
    """Where one highlight starts and ends, following the engagement curve.

    The clip covers the whole rise and fall around the peak: it grows outward while
    the curve is above a low "still interesting" level and stops at the valley before
    the next moment. Only a moment shorter than min_len is padded, toward the side
    with more engagement, and only a moment longer than cap is trimmed."""
    duration = len(curve)
    lo = base + (pv - base) * 0.3 if pv > base else pv * 0.4
    hot = base + (pv - base) * 0.6 if pv > base else pv * 0.55

    def edge(i: int, step: int) -> int:
        while 0 <= i + step < duration:
            nxt, cur = curve[i + step], curve[i]
            if nxt < lo:
                break
            # out of the hot core and the curve climbs again: that's the next moment
            if cur < hot and nxt > cur + 0.02:
                break
            i += step
        return i

    a, b = edge(peak, -1), edge(peak, 1) + 1
    # lead-in for context (replays cluster on the payoff), short tail so it doesn't cut mid-word
    a -= min(max(3, int((b - a) * 0.25)), 12)
    b += 3
    a, b = max(0, a), min(duration, b)

    while b - a < min_len and (a > 0 or b < duration):
        left = curve[a - 1] if a > 0 else -1.0
        right = curve[b] if b < duration else -1.0
        if left >= right:
            a -= 1
        else:
            b += 1
    if b - a > cap:
        # keep the peak, give the lead-in about a third of what's left
        a = max(a, min(peak - (cap // 3), b - cap))
        b = a + cap
    return a, b


def pick_highlights(curve: list[float], sources: dict[str, list[float]], n: int,
                    min_len: int, max_len: int, skip_intro: int,
                    allow_overflow: bool = True) -> list[Highlight]:
    """allow_overflow: if a high-engagement stretch is longer than max_len, keep all of it
    (up to OVERFLOW_FACTOR x max_len) instead of cutting the moment short."""
    duration = len(curve)
    cap = max_len * OVERFLOW_FACTOR if allow_overflow else max_len
    # "typical" engagement level; a moment is hot only when well above it
    base = sorted(curve)[duration // 2] if duration else 0.0
    work = curve[:]
    for s in range(min(skip_intro, duration)):
        work[s] = 0.0
    spans: list[list] = []          # [start, end, peak_value]
    for _ in range(n * 4):
        if len(spans) >= n:
            break
        peak = max(range(duration), key=lambda i: work[i]) if duration else 0
        pv = work[peak] if duration else 0
        if pv <= 0.05:
            break
        a, b = _moment_bounds(curve, peak, pv, base, min_len, cap)

        # suppress this region so the next pick is a different moment
        gap = max(10, (b - a) // 2)
        for s in range(max(0, a - gap), min(duration, b + gap)):
            work[s] = 0.0

        # never return overlapping clips: merge into a neighbour, or trim to the free gap
        hits = [sp for sp in spans if a < sp[1] + 2 and b > sp[0] - 2]
        if hits:
            ma, mb = min([a] + [sp[0] for sp in hits]), max([b] + [sp[1] for sp in hits])
            if allow_overflow and mb - ma <= cap:
                for sp in hits:
                    spans.remove(sp)
                spans.append([ma, mb, max([pv] + [sp[2] for sp in hits])])
                continue
            lo = max([0] + [sp[1] for sp in spans if sp[1] <= peak])
            hi = min([duration] + [sp[0] for sp in spans if sp[0] >= peak])
            a, b = max(a, lo), min(b, hi)
            if b - a < max(5, min_len // 2):
                continue
        spans.append([a, b, pv])

    out: list[Highlight] = []
    for a, b, pv in sorted(spans):
        reasons = []
        if b - a > max_len:
            reasons.append(f"long moment - ran past max ({b - a}s)")
        seg = range(a, max(a + 1, b))
        for name, label in (("replay", "replay peak"), ("comments", "comment mentions"),
                            ("audio", "audio spike")):
            c = sources.get(name)
            if c:
                v = max(c[i] for i in seg if i < len(c))
                if v >= 0.35:
                    reasons.append(f"{label} {int(v * 100)}%")
        if len(reasons) == (1 if b - a > max_len else 0):
            reasons.append("combined signal")
        out.append(Highlight(float(a), float(b), round(pv * 100, 1), reasons))
    return out


def analyze(url: str, n_clips: int = 5, min_len: int = 30, max_len: int = 60,
            use_comments: bool = True, audio_mode: str = "auto", skip_intro: int = 10,
            log=lambda m: None, allow_overflow: bool = True) -> Analysis:
    """audio_mode: 'auto' (only when no replay graph), 'always', 'never'."""
    log("Reading video info" + (" and comments…" if use_comments else "…"))
    info = fetch_info(url, use_comments)
    if info.get("_type") == "playlist":
        raise RuntimeError("That's a playlist link. Paste a single video link.")
    duration = int(info.get("duration") or 0)
    if duration <= 0:
        raise RuntimeError("Couldn't get the video length (live streams aren't supported).")

    notes: list[str] = []
    sources: dict[str, list[float]] = {}

    hm = heatmap_curve(info, duration)
    if hm:
        sources["replay"] = hm
        notes.append("Using YouTube's 'Most replayed' graph.")
    else:
        notes.append("No 'Most replayed' graph for this video (usually too new or too few views).")

    if use_comments:
        cc, hits = comment_curve(info, duration)
        if cc:
            sources["comments"] = cc
            notes.append(f"Found {hits} timestamps in comments.")
        else:
            notes.append("Not enough timestamps in comments to use.")

    if audio_mode == "always" or (audio_mode == "auto" and not hm):
        ac = audio_curve(url, duration, log)
        if ac:
            sources["audio"] = ac
            notes.append("Analyzed audio loudness spikes.")
        else:
            notes.append("Audio analysis failed.")

    if not sources:
        raise RuntimeError("No engagement data available for this video. Try enabling audio analysis.")

    weights = {"replay": 1.0, "comments": 0.6, "audio": 0.4}
    total_w = sum(weights[k] for k in sources)
    curve = [sum(sources[k][i] * weights[k] for k in sources) / total_w for i in range(duration)]
    curve = _normalize(curve)

    highlights = pick_highlights(curve, sources, n_clips, min_len, max_len, skip_intro,
                                 allow_overflow)
    return Analysis(url=url, video_id=info.get("id", ""), title=info.get("title", "video"),
                    duration=duration, curve=curve, sources=sources,
                    highlights=highlights, notes=notes, caption_lang=pick_caption_lang(info),
                    storyboard=pick_storyboard(info),
                    comment_times=comment_mentions(info, duration) if use_comments else [])


# --------------------------------------------------------------------------- split into parts
PART_PRESETS = {
    "TikTok max - 10 min (600s)": 600,
    "TikTok web upload - 60 min": 3600,
    "3 min (Shorts / Reels)": 180,
    "90 sec (Reels sweet spot)": 90,
    "60 sec": 60,
}


def _pause_points(words: list) -> list[tuple[float, float]]:
    """(time, strength) for gaps between spoken words; sentence ends count double."""
    pts = []
    for (s1, e1, w1), (s2, _, _) in zip(words, words[1:]):
        gap = s2 - e1 if s2 > e1 else s2 - s1 - 0.25
        strength = max(0.0, gap)
        if w1.rstrip('"\')]').endswith((".", "?", "!")):
            strength = strength * 2 + 0.5
        if strength >= 0.3:
            pts.append(((e1 + s2) / 2 if s2 > e1 else s2 - 0.05, strength))
    return pts


def split_points(duration: float, part_len: float, pauses: list[tuple[float, float]]) -> list[float]:
    """Cut times for near-equal parts, none longer than part_len, snapped to pauses."""
    cuts, start = [], 0.0
    limit = part_len
    part_len = part_len - 0.1        # margin so time rounding can never push a part over the limit
    tol = min(20.0, part_len * 0.15)
    n_total = math.ceil(duration / part_len - 1e-9)   # fewest parts that fit the limit
    while duration - start > part_len:
        remaining = duration - start
        n_left = max(2, n_total - len(cuts))
        target = start + remaining / n_left          # balanced, so the last part isn't tiny
        hi = min(start + part_len, target + tol)     # never exceed the platform limit
        # cutting earlier than this would force an extra part later on
        lo = max(target - tol, duration - part_len * (n_left - 1))
        cands = [(t, s) for t, s in pauses if lo <= t <= hi]
        if cands:
            # strongest pause wins; small penalty for drifting from the balanced target
            cut = max(cands, key=lambda p: p[1] - abs(p[0] - target) / (tol * 4))[0]
        else:
            cut = min(target, start + part_len)
        # whole hundredths, rounded up: keeps the remaining parts feasible, and the 0.1s
        # margin above still keeps this part under the real limit
        cut = math.ceil(cut * 100) / 100
        if cut <= start:
            cut = start + min(part_len, duration - start)
        cuts.append(cut)
        start = cut
    assert all(b - a <= limit for a, b in zip([0.0] + cuts, cuts + [duration]))
    return cuts


def plan_parts(url: str, part_len: int = 600, smart_cuts: bool = True,
               log=lambda m: None) -> Analysis:
    log("Reading video info…")
    info = fetch_info(url, comments=False)
    if info.get("_type") == "playlist":
        raise RuntimeError("That's a playlist link. Paste a single video link.")
    duration = int(info.get("duration") or 0)
    if duration <= 0:
        raise RuntimeError("Couldn't get the video length (live streams aren't supported).")
    hm = heatmap_curve(info, duration)
    a = Analysis(url=url, video_id=info.get("id", ""), title=info.get("title", "video"),
                 duration=duration, curve=hm or [0.0] * duration,
                 sources={"replay": hm} if hm else {}, highlights=[], notes=[],
                 caption_lang=pick_caption_lang(info), mode="parts",
                 storyboard=pick_storyboard(info))
    pauses = []
    if smart_cuts and duration > part_len:
        words = fetch_caption_words(a, log)
        pauses = _pause_points(words)
        a.notes.append("Cuts snapped to pauses in speech." if pauses
                       else "No captions to find pauses - using even cuts.")
    cuts = split_points(float(duration), float(part_len), pauses)
    edges = [0.0] + cuts + [float(duration)]
    total = len(edges) - 1
    pause_set = {math.ceil(t * 100) / 100 for t, _ in pauses}
    for i in range(total):
        s, e = edges[i], edges[i + 1]
        why = []
        if i + 1 < total:
            why.append("ends at a pause in speech" if e in pause_set else "even cut")
        else:
            why.append("final part")
        a.highlights.append(Highlight(s, e, 0, why, label=f"Part {i + 1} of {total}"))
    a.notes.insert(0, f"{total} part(s), each at most {fmt_time(part_len)}.")
    return a


# --------------------------------------------------------------------------- manual picking
def load_video(url: str, log=lambda m: None) -> Analysis:
    """Load a video for hand-picking clips: no automatic picks, replay graph shown as a guide."""
    log("Reading video info…")
    info = fetch_info(url, comments=False)
    if info.get("_type") == "playlist":
        raise RuntimeError("That's a playlist link. Paste a single video link.")
    duration = int(info.get("duration") or 0)
    if duration <= 0:
        raise RuntimeError("Couldn't get the video length (live streams aren't supported).")
    hm = heatmap_curve(info, duration)
    notes = ["Drag on the timeline to mark a clip."]
    notes.append("Blue line = YouTube's 'Most replayed' graph." if hm
                 else "No 'Most replayed' graph for this video.")
    return Analysis(url=url, video_id=info.get("id", ""), title=info.get("title", "video"),
                    duration=duration, curve=hm or [0.0] * duration,
                    sources={"replay": hm} if hm else {}, highlights=[], notes=notes,
                    caption_lang=pick_caption_lang(info), mode="manual",
                    storyboard=pick_storyboard(info))


def pick_storyboard(info: dict) -> dict | None:
    """Choose YouTube's thumbnail sheets: 160x90 frames if not too many sheets, else smaller."""
    sbs = [f for f in info.get("formats") or []
           if str(f.get("format_id", "")).startswith("sb") and f.get("fragments")
           and f.get("rows") and f.get("columns") and f.get("fps")]
    if not sbs:
        return None
    sbs.sort(key=lambda f: -(f.get("width") or 0))          # biggest first
    good = [f for f in sbs if (f.get("width") or 0) <= 160 and len(f["fragments"]) <= 40]
    f = good[0] if good else sbs[-1]
    return {"width": f["width"], "height": f["height"], "rows": f["rows"],
            "cols": f["columns"], "interval": 1.0 / f["fps"],
            "urls": [fr["url"] for fr in f["fragments"]]}


def download_storyboard(sb: dict, dest: str) -> list[str]:
    """Download the thumbnail sheets and convert them to PNG (Tk can't show JPEG)."""
    import urllib.request
    os.makedirs(dest, exist_ok=True)
    out = []
    for i, u in enumerate(sb["urls"]):
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
        # YouTube serves WebP under a .jpg name - pick the extension from the content
        ext = "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else \
              "png" if data[:4] == b"\x89PNG" else "jpg"
        src = os.path.join(dest, f"s{i}.{ext}")
        with open(src, "wb") as f:
            f.write(data)
        png = os.path.join(dest, f"s{i}.png")
        if ext != "png":
            subprocess.run([FFMPEG, "-v", "error", "-y", "-i", src, png],
                           creationflags=CREATE_NO_WINDOW)
        out.append(png if os.path.exists(png) else None)
    return out          # index = sheet number; None where a sheet failed


def storyboard_cell(sb: dict, t: float) -> tuple[int, int, int]:
    """(sheet index, x, y) of the thumbnail nearest time t."""
    per = sb["rows"] * sb["cols"]
    idx = max(0, int(t / sb["interval"]))
    idx = min(idx, len(sb["urls"]) * per - 1)
    sheet, pos = divmod(idx, per)
    return sheet, (pos % sb["cols"]) * sb["width"], (pos // sb["cols"]) * sb["height"]


# --------------------------------------------------------------------------- captions
def pick_caption_lang(info: dict) -> str | None:
    """Prefer human-made subs in the video's language, then its original auto captions."""
    lang = (info.get("language") or "en").split("-")[0]
    subs = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    for k in subs:
        if k.split("-")[0] == lang and k != "live_chat":
            return k
    for k in (f"{lang}-orig", lang):
        if k in auto:
            return k
    for k in auto:
        if k.endswith("-orig"):
            return k
    if "en" in subs:
        return "en"
    return "en" if "en" in auto else None


def fetch_caption_words(a: Analysis, log=lambda m: None) -> list:
    """Word-level (start, end, text) list for the whole video, cached on the Analysis."""
    if a.caption_words is not None:
        return a.caption_words
    a.caption_words = []
    if not (YTDLP and a.caption_lang):
        return a.caption_words
    log("Fetching captions…")
    with tempfile.TemporaryDirectory(prefix="hlsub_") as tmp:
        _run([YTDLP, "--no-playlist", "--no-warnings", "--skip-download", "--write-subs",
              "--write-auto-subs", "--sub-langs", a.caption_lang, "--sub-format", "json3",
              "-o", os.path.join(tmp, "s.%(ext)s"), a.url], timeout=300)
        files = glob.glob(os.path.join(tmp, "*.json3"))
        if not files:
            return a.caption_words
        with open(files[0], encoding="utf-8") as f:
            data = json.load(f)
    words = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs or "tStartMs" not in ev:
            continue
        t0 = ev["tStartMs"] / 1000
        dur = (ev.get("dDurationMs") or 2000) / 1000
        parts = [(t0 + s.get("tOffsetMs", 0) / 1000, (s.get("utf8") or "").strip()) for s in segs]
        parts = [(t, w) for t, w in parts if w and w != "\n"]
        for i, (t, w) in enumerate(parts):
            end = parts[i + 1][0] if i + 1 < len(parts) else t0 + dur
            # a segment may hold a full phrase (manual subs) - split into words, spread evenly
            toks = w.split()
            step = max(0.05, (end - t) / max(1, len(toks)))
            for j, tok in enumerate(toks):
                words.append((t + j * step, t + (j + 1) * step, tok))
    words.sort(key=lambda x: x[0])
    # clip each word's end to the next word's start so captions never overlap
    for i in range(len(words) - 1):
        s, e, w = words[i]
        words[i] = (s, min(e, words[i + 1][0]) if words[i + 1][0] > s else e, w)
    a.caption_words = words
    return words


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


BELOW_CAPTIONS = "Below captions (center)"
WATERMARK_POS = {BELOW_CAPTIONS: 2, "Lower right": 3, "Lower left": 1,
                 "Upper right": 9, "Upper left": 7}
WATERMARK_SIZE = {"Small": 0.75, "Medium": 1.0, "Large": 1.35}


def _wm_clean(text: str) -> str:
    return text.replace("{", "").replace("}", "").replace("\\", "").strip()


def watermark_style(pos: str, size: str, play_w: int, play_h: int) -> str:
    """ASS style line for a semi-transparent username watermark."""
    base = min(play_w, play_h)                                  # 1080 for both 16:9 and 9:16
    fs = round(base * 0.05 * WATERMARK_SIZE.get(size, 1.0))     # ~54px at 1080
    margin_x = round(play_w * 0.04)
    margin_y = round(play_h * (0.05 if play_h > play_w else 0.045))
    if pos == BELOW_CAPTIONS:
        # vertical: captions sit 620px above the bottom of the 1920px frame, so this puts the
        # watermark just under them; horizontal (no captions): centred, a little above the edge
        margin_y = round(play_h * 0.285) if play_h > play_w else round(play_h * 0.09)
    align = WATERMARK_POS.get(pos, 3)
    # 35% transparent white text with a soft dark outline - readable on any background
    return (f"Style: WM,Arial,{fs},&H59FFFFFF,&H59FFFFFF,&H80000000,&H00000000,-1,0,0,0,"
            f"100,100,1,0,1,{max(2, fs // 18)},1,{align},{margin_x},{margin_x},{margin_y},1\n")


def _title_clean(text: str, caps: bool) -> str:
    t = text.replace("{", "").replace("}", "").replace("\\", "").strip()
    t = " ".join(t.split())
    # "|" lets the user force a line break, e.g. "ABANGAN BUKAS:|LANS AT MIKEE"
    t = "\\N".join(p.strip() for p in t.split("|") if p.strip())
    return t.upper() if caps else t


def build_ass(words: list, start: float, end: float, path: str, words_per_line: int = 3,
              label: str | None = None, watermark: dict | None = None,
              title: dict | None = None, cta: str | None = None, cta_secs: float = 3.0) -> int:
    """Write Shorts-style captions (big, bold, centered, current word highlighted).
    label: optional tag shown at the top for the whole clip, e.g. "Part 2 of 5".
    watermark: optional {"text", "pos", "size"} shown for the whole clip.
    title: optional {"text", "caps", "bottom_y"} headline drawn above the video, its last
           line ending at bottom_y (pixels in the 1080x1920 frame).
    cta: optional call to action, e.g. "Follow for the next part!", that pops in over the middle
         of the video for the last cta_secs seconds."""
    clip = [(max(0.0, s - start), min(end, e) - start, w.replace("{", "").replace("}", ""))
            for s, e, w in words
            if e > start and s < end
            and not (w[:1] in "[(" and w.rstrip(".,!?")[-1:] in "])")]   # [Music], (Laughter)
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
        "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Cap,Arial Black,92,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,"
        "0,0,1,7,3,2,80,80,620,1\n"
        "Style: Tag,Arial Black,78,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,"
        "0,0,3,18,0,8,80,80,190,1\n"
        "Style: Title,Arial Black,88,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,"
        "0,0,1,3,0,2,60,60,0,1\n"
        # yellow box, black text: an end card that reads on any video
        "Style: CTA,Arial Black,84,&H00111111,&H00111111,&H0000D7FF,&H0000D7FF,-1,0,0,0,100,100,"
        "0,0,3,26,0,5,90,90,0,1\n"
        + (watermark_style(watermark["pos"], watermark["size"], 1080, 1920) if watermark else "")
        + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    if title:
        ttxt = _title_clean(title.get("text", ""), title.get("caps", True))
        if ttxt:
            y = int(title.get("bottom_y", 620))
            lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(end - start + 1)},Title,,0,0,0,,"
                         f"{{\\an2\\pos(540,{y})}}{ttxt}")
    if watermark and _wm_clean(watermark["text"]):
        lines.append(f"Dialogue: 2,{_ass_time(0)},{_ass_time(end - start + 1)},WM,,0,0,0,,"
                     + _wm_clean(watermark["text"]))
    if label:
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(end - start + 1)},Tag,,0,0,0,,"
                     + label.upper().replace("{", "").replace("}", ""))
    ctxt = _title_clean(cta or "", True)
    if ctxt:
        dur = end - start
        cs = max(0.0, dur - min(cta_secs, dur * 0.5))
        # pops in (fade + a little bounce) and stays to the very end
        lines.append(f"Dialogue: 3,{_ass_time(cs)},{_ass_time(dur + 1)},CTA,,0,0,0,,"
                     f"{{\\an5\\pos(540,960)\\fad(150,0)\\fscx70\\fscy70"
                     f"\\t(0,180,\\fscx108\\fscy108)\\t(180,300,\\fscx100\\fscy100)}}{ctxt}")
    for i in range(0, len(clip), words_per_line):
        group = clip[i:i + words_per_line]
        g_end = clip[i + words_per_line][0] if i + words_per_line < len(clip) else group[-1][1]
        g_end = min(g_end, group[0][0] + 3.0)
        for k, (ws, we, _) in enumerate(group):
            w_end = group[k + 1][0] if k + 1 < len(group) else g_end
            if w_end <= ws:
                continue
            txt = " ".join(
                ("{\\c&H00E5FF&}" + w.upper() + "{\\c&HFFFFFF&}") if j == k else w.upper()
                for j, (_, _, w) in enumerate(group)).replace("\\N", " ")
            lines.append(f"Dialogue: 0,{_ass_time(ws)},{_ass_time(w_end)},Cap,,0,0,0,,{txt}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(lines) + "\n")
    return len(lines)


# --------------------------------------------------------------------------- vertical
SHORT_FRAMING = ("Blurred background", "Black bars", "Center crop (fill)")


def video_size(path: str) -> tuple[int, int] | None:
    if not FFPROBE:
        return None
    r = _run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
              "stream=width,height", "-of", "csv=p=0:s=x", path], timeout=60)
    try:
        w, h = r.stdout.strip().splitlines()[0].split("x")[:2]
        return int(w), int(h)
    except (ValueError, IndexError):
        return None


def title_bottom_y(framing: str, size: tuple[int, int] | None) -> int:
    """Where the headline's last line should end so it sits just above the video."""
    if framing.startswith("Center"):
        return 560                      # video fills the frame: headline goes in the top area
    w, h = size or (16, 9)
    shown_h = min(1920, round(1080 * h / max(1, w)))
    top = (1920 - shown_h) // 2
    return max(330, top - 40)           # keep clear of the "Part X of Y" tag at the very top


# --------------------------------------------------------------------------- video encoder
# "auto": use the graphics card's H.264 encoder when it works (AMD AMF, NVIDIA NVENC, Intel QSV),
# else the CPU (libx264). "cpu": always the CPU. A GPU encode that fails is redone on the CPU.
VIDEO_ENCODER = "auto"
_GPU_ENCODERS = {
    "h264_amf": ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22"],
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0"],
    "h264_qsv": ["-c:v", "h264_qsv", "-global_quality", "21", "-preset", "medium"],
}
CPU_ENCODER = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
_gpu_found: str | None | bool = False      # False = not checked yet, None = no working GPU encoder


def gpu_encoder() -> str | None:
    """The first GPU encoder that can really encode on this PC (checked once with a tiny test)."""
    global _gpu_found
    if _gpu_found is not False:
        return _gpu_found
    _gpu_found = None
    if not FFMPEG:
        return None
    listed = _run([FFMPEG, "-hide_banner", "-encoders"]).stdout or ""
    for name, args in _GPU_ENCODERS.items():
        if name not in listed:
            continue
        try:
            test = _run([FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                         "color=c=black:s=1080x1920:r=30:d=0.5", *args, "-pix_fmt", "yuv420p",
                         "-f", "null", "-"], timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if test.returncode == 0:
            _gpu_found = name
            break
    return _gpu_found


def video_encoder_args() -> list[str]:
    if VIDEO_ENCODER != "cpu":
        g = gpu_encoder()
        if g:
            return _GPU_ENCODERS[g]
    return CPU_ENCODER


def _encode_with_fallback(build, run):
    """run(build(encoder_args)); if a GPU encode fails, stop using the GPU and redo it on the CPU."""
    global _gpu_found
    enc = video_encoder_args()
    try:
        run(build(enc))
    except RuntimeError:
        if enc is CPU_ENCODER:
            raise
        _gpu_found = None
        run(build(CPU_ENCODER))


def _framing_vf(framing: str) -> str:
    if framing.startswith("Center"):
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
    elif framing.startswith("Black"):
        vf = ("scale=1080:1920:force_original_aspect_ratio=decrease,"
              "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
    else:
        vf = ("split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
              "boxblur=30:3,eq=brightness=-0.08[bg];[b]scale=1080:1920:force_original_aspect_ratio"
              "=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    return vf


def make_short(src: str, dst: str, framing: str, ass_path: str | None,
               on_progress=lambda pct: None, length: float = 0) -> None:
    vf = _framing_vf(framing)
    cwd = None
    if ass_path:
        # run from the subtitle's folder so the filter needs no Windows path escaping
        cwd = os.path.dirname(ass_path)
        vf += f",ass={os.path.basename(ass_path)}"
    _encode_with_fallback(
        lambda enc: [FFMPEG, "-y", "-v", "error", "-stats", "-i", src, "-vf", vf, *enc,
                     "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k",
                     "-movflags", "+faststart", dst],
        lambda args: _run_render(args, cwd, on_progress, length))


# --------------------------------------------------------------------------- covers
def cover_paths(video: str) -> tuple[str, str]:
    """(cover image, clean frame it is made from) for a rendered vertical video."""
    base = video[:-4]
    return base + " (cover).jpg", base + " (cover frame).jpg"


def save_cover_frame(src: str, frame_jpg: str, framing: str, at: float) -> bool:
    """One clean 1080x1920 frame (same framing as the short, no text) to build covers on."""
    r = _run([FFMPEG, "-y", "-v", "error", "-ss", f"{max(0.0, at):.2f}", "-i", src,
              "-frames:v", "1", "-vf", _framing_vf(framing), "-q:v", "2", frame_jpg], timeout=120)
    return r.returncode == 0 and os.path.isfile(frame_jpg)


def make_cover(frame_jpg: str, out_jpg: str, text: str, label: str | None = None,
               caps: bool = True) -> str:
    """Cover image: the frame with a big title and an optional tag ("Part 2 of 3").
    Text stays inside the middle 1080x1440, which is what TikTok shows on the profile grid."""
    if not os.path.isfile(frame_jpg):
        raise RuntimeError("The cover frame is missing. Re-render the video to make one.")
    title = _title_clean(text or "", caps)
    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
        "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: CT,Arial Black,112,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,"
        "0,0,1,8,4,2,60,60,0,1\n"
        "Style: CL,Arial Black,80,&H00111111,&H00111111,&H0000D7FF,&H0000D7FF,-1,0,0,0,100,100,"
        "0,0,3,20,0,8,80,80,0,1\n"
        "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    if title:
        lines.append(f"Dialogue: 1,0:00:00.00,0:00:05.00,CT,,0,0,0,,{{\\an2\\pos(540,640)}}{title}")
    if label:
        tag = label.upper().replace("{", "").replace("}", "")
        lines.append(f"Dialogue: 1,0:00:00.00,0:00:05.00,CL,,0,0,0,,{{\\an8\\pos(540,1330)}}{tag}")
    with tempfile.TemporaryDirectory(prefix="hlcover_") as tmp:
        with open(os.path.join(tmp, "cover.ass"), "w", encoding="utf-8") as f:
            f.write(header + "\n".join(lines) + "\n")
        r = _run([FFMPEG, "-y", "-v", "error", "-i", os.path.abspath(frame_jpg), "-frames:v", "1",
                  "-vf", "ass=cover.ass", "-q:v", "2", os.path.abspath(out_jpg)], timeout=120, cwd=tmp)
    if r.returncode != 0 or not os.path.isfile(out_jpg):
        raise RuntimeError("Could not make the cover image:\n" + (r.stderr or "")[-300:])
    return out_jpg


def _run_render(args: list[str], cwd: str | None, on_progress, length: float) -> None:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", cwd=cwd,
                            creationflags=CREATE_NO_WINDOW)
    tail = []
    buf = ""
    time_re = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
    while True:
        ch = proc.stdout.read(1)
        if not ch:
            break
        if ch in "\r\n":
            if buf:
                tail = (tail + [buf])[-6:]
                m = time_re.search(buf)
                if m and length:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    on_progress(min(99.0, 100 * t / length))
            buf = ""
        else:
            buf += ch
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Vertical conversion failed:\n" + "\n".join(tail[-3:]))


# --------------------------------------------------------------------------- download
QUALITY = {
    "Best available": "bv*+ba/b",
    "1080p": "bv*[height<=1080]+ba/b[height<=1080]",
    "720p": "bv*[height<=720]+ba/b[height<=720]",
    "480p": "bv*[height<=480]+ba/b[height<=480]",
    "Audio only (MP3)": "ba/b",
}


def _safe(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(".")
    return name[:80] or "video"


def download_clip(url: str, title: str, h: Highlight, index: int, out_dir: str,
                  quality: str, on_progress=lambda pct, line: None) -> str:
    if not (YTDLP and FFMPEG):
        raise RuntimeError("yt-dlp or ffmpeg is missing.")
    os.makedirs(out_dir, exist_ok=True)
    stamp = f"{fmt_time(h.start).replace(':', '-')}_to_{fmt_time(h.end).replace(':', '-')}"
    if h.label:
        base = f"{_safe(title)} - {h.label}"
    else:
        base = f"{_safe(title)} - clip {index} ({stamp})"
    audio_only = quality.startswith("Audio")
    args = [YTDLP, "--no-playlist", "--newline", "--no-warnings",
            "--ffmpeg-location", os.path.dirname(FFMPEG),
            "-f", QUALITY.get(quality, QUALITY["1080p"]),
            "--download-sections", f"*{h.start:.2f}-{h.end:.2f}",
            "--force-keyframes-at-cuts",
            "-o", os.path.join(out_dir, base + ".%(ext)s")]
    if audio_only:
        args += ["-x", "--audio-format", "mp3"]
    else:
        args += ["--merge-output-format", "mp4", "--remux-video", "mp4"]
    args.append(url)

    # YouTube sometimes answers 403 for a freshly issued stream link; a new attempt
    # fetches new links and usually succeeds
    for attempt in range(3):
        try:
            _run_download(args, h, on_progress)
            break
        except RuntimeError as err:
            if attempt == 2 or "403" not in str(err):
                raise
            for leftover in glob.glob(os.path.join(out_dir, glob.escape(base) + ".*")):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
            time.sleep(2 + attempt * 3)
    ext = "mp3" if audio_only else "mp4"
    path = os.path.join(out_dir, f"{base}.{ext}")
    on_progress(100.0, "done")
    return path


def _run_download(args: list[str], h: Highlight, on_progress) -> None:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
    last = []
    pct_re = re.compile(r"(\d+(?:\.\d+)?)%")
    time_re = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        last = (last + [line])[-15:]
        m = time_re.search(line)            # ffmpeg section download reports time=
        if m:
            t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            on_progress(min(99.0, 100 * t / max(1.0, h.length)), line)
            continue
        m = pct_re.search(line)
        if "[download]" in line and m:
            on_progress(float(m.group(1)), line)
    proc.wait()
    if proc.returncode != 0:
        msg = "\n".join(last[-4:]) or "Download failed."
        if any("403" in l for l in last):
            msg = "YouTube refused the download (HTTP 403).\n" + msg
        raise RuntimeError(msg)


def _ffmpeg_progress(args: list[str], cwd: str | None, length: float, on_progress) -> None:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", cwd=cwd,
                            creationflags=CREATE_NO_WINDOW)
    tail, buf = [], ""
    time_re = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
    while True:
        ch = proc.stdout.read(1)
        if not ch:
            break
        if ch in "\r\n":
            if buf:
                tail = (tail + [buf])[-6:]
                m = time_re.search(buf)
                if m and length:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    on_progress(min(99.0, 100 * t / length))
            buf = ""
        else:
            buf += ch
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("\n".join(tail[-3:]) or "ffmpeg failed")


def apply_watermark(path: str, watermark: dict, length: float,
                    on_progress=lambda pct: None) -> None:
    """Burn the watermark into a (horizontal) video file in place."""
    text = _wm_clean(watermark.get("text", ""))
    if not text:
        return
    with tempfile.TemporaryDirectory(prefix="hlwm_") as tmp:
        ass = os.path.join(tmp, "wm.ass")
        with open(ass, "w", encoding="utf-8") as f:
            f.write("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n"
                    "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\nFormat: Name, "
                    "Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
                    "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                    + watermark_style(watermark.get("pos", "Lower right"),
                                      watermark.get("size", "Medium"), 1920, 1080)
                    + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
                      "MarginV, Effect, Text\n"
                    f"Dialogue: 0,{_ass_time(0)},{_ass_time(length + 5)},WM,,0,0,0,,{text}\n")
        out = os.path.join(tmp, "out.mp4")
        _encode_with_fallback(
            lambda enc: [FFMPEG, "-y", "-v", "error", "-stats", "-i", path, "-vf", "ass=wm.ass",
                         *enc, "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", out],
            lambda args: _ffmpeg_progress(args, tmp, length, on_progress))
        os.replace(out, path)


def export_clip(a: Analysis, h: Highlight, index: int, out_dir: str, quality: str,
                watermark: dict | None = None,
                on_progress=lambda pct, line: None, log=lambda m: None) -> str:
    """Download a horizontal clip (or MP3), then watermark it if asked."""
    wm = watermark if (watermark and _wm_clean(watermark.get("text", ""))
                       and not quality.startswith("Audio")) else None
    split = 0.6 if wm else 1.0
    path = download_clip(a.url, a.title, h, index, out_dir, quality,
                         lambda p, l: on_progress(p * split, l))
    if wm:
        log("Adding watermark…")
        apply_watermark(path, wm, h.length, lambda p: on_progress(60 + p * 0.4, ""))
    on_progress(100.0, "done")
    return path


def export_short(a: Analysis, h: Highlight, index: int, out_dir: str, quality: str,
                 framing: str, captions: bool, keep_horizontal: bool,
                 on_progress=lambda pct, line: None, log=lambda m: None,
                 show_label: bool = False, watermark: dict | None = None,
                 title: str | None = None, title_caps: bool = True,
                 cta: str | None = None, cover_frame: bool = False) -> list[str]:
    """Download the clip, then render a 1080x1920 version (optionally captioned/labelled).
    cta: call to action shown over the last 3 seconds, e.g. "Follow for the next part!".
    title: headline above the video; the clip's own h.title wins over this default."""
    if watermark and not _wm_clean(watermark.get("text", "")):
        watermark = None
    headline = (h.title or title or "").strip()
    if quality.startswith("Audio"):
        quality = "1080p"
    # download phase = 0-50%, render phase = 50-100%
    src = download_clip(a.url, a.title, h, index, out_dir, quality,
                        lambda p, l: on_progress(p * 0.5, l))
    dst = src[:-4] + (" (vertical).mp4" if h.label else " (Short).mp4")
    label = h.label if (show_label and h.label) else None
    with tempfile.TemporaryDirectory(prefix="hlshort_") as tmp:
        ass = None
        words = []
        if captions:
            words = fetch_caption_words(a, log)
            if not words:
                log("No captions available for this part - rendering without them.")
        tdict = None
        if headline:
            tdict = {"text": headline, "caps": title_caps,
                     "bottom_y": title_bottom_y(framing, video_size(src))}
        if words or label or watermark or tdict or (cta or "").strip():
            ass = os.path.join(tmp, "caps.ass")
            if build_ass(words, h.start, h.end, ass, label=label, watermark=watermark,
                         title=tdict, cta=cta) == 0:
                ass = None
        log(f"Rendering vertical video for {h.label or f'clip {index}'}…")
        make_short(src, dst, framing, ass, lambda p: on_progress(50 + p * 0.5, ""), h.length)
    if cover_frame:              # a clean frame ~40% in, for make_cover (the source is deleted next)
        if not save_cover_frame(src, cover_paths(dst)[1], framing, max(1.0, h.length * 0.4)):
            log("Couldn't grab a frame for the cover.")
    on_progress(100.0, "done")
    if keep_horizontal:
        if watermark:
            log("Adding watermark to the horizontal copy…")
            apply_watermark(src, watermark, h.length)
        return [src, dst]
    try:
        os.remove(src)
    except OSError:
        pass
    return [dst]
