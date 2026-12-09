"""survivor (and other non-sports shows) on the pi: clip ViT-B/32 (onnxruntime) + a logistic "show head" -> ad or show.

two uses, same encoder + head as tools/skipmap.py on the mac (open_clip ViT-B-32 laion2b_s34b_b79k -> heads/head_e4.npz):

  offline  tools/skipmap.py map ... --onnx clip.onnx: a skip map from a collected frames dir, built on the pi (no torch,
           no scipy). breaks_from() is the one map rule (9 s median -> ad runs >= 60 s -> edges snapped to black frames);
           the mac path uses it too.
  live     live.py --player --show-head head.npz --clip-model clip.onnx (opt-in): while the tv plays a show the head knows
           (title matches --show-titles, or the phone set control.json "mode": "show"), each frame is scored by clip +
           the head, smoothed CAUSALLY (running median of the last few frames + enter / leave hysteresis), and that
           verdict covers / mutes instead of the sports detector (which calls survivor itself an ad). a skip map, when
           one exists for the recording, still wins over both.

pieces:
  clip_input_file / frame_input   the exact pixels open_clip saw (see their docstrings)
  ClipEncoder      onnx session: pixels -> L2-normalized 512-d embedding (tools/export_clip.py's graph)
  load_head, head_proba           the .npz from tools/skipmap.py fit (keys w, b)
  median_filter, breaks_from, is_black   the offline map rule, numpy only
  ShowDetector     pure, causal: step(t, p) -> (smoothed p, hide)
  pick_mode        pure: (control mode, title, pattern, mapped) -> "map" | "show" | "sports"
  ShowMode         live.py's glue: title poll, clip scoring, verdict for steer, status.json fields

cv2 / onnxruntime / PIL are imported lazily so the pure parts (and their tests) need numpy only.
"""
import logging
import re
import time

import numpy as np

from adswap.guards import RateLimiter
from adswap.recorder import watch_id
from adswap.state import BREAK, GAME

log = logging.getLogger("adswap.showhead")

SIZE = 224
MIN_BREAK_S = 60      # survivor breaks are 2-5 min; night-vision scenes give ~20 s false runs
SNAP_S = 15
SMOOTH = 9
MODES = ("auto", "sports", "show")
DEFAULT_TITLES = r"\bsurvivor\b"

# live defaults: picked on s51 e5-e8 + e10 (head fit on e4) with the mac maps as truth, 1 frame per video second:
# median of 5, enter 0.8, leave 0.5 -> 96.9% of ad seconds covered, 0.88% of show seconds covered (mostly the
# 1-3 s at the break edges, where the maps themselves are ~2 s accurate), 6 false covers in 5 episodes,
# cover goes up a median 2 s after a break starts and comes down a median 3 s after it ends.
LIVE_MEDIAN = 5
LIVE_ENTER = 0.8
LIVE_LEAVE = 0.5


# ---------- pixels ----------

def _resize_crop(rgb):
    """open_clip's val transform on an RGB uint8 array: shortest side -> 224 (PIL bicubic, torchvision's int()
    rounding), center crop 224 -> 1x3x224x224 float32 in [0, 1]. mean/std are inside the onnx (tools/export_clip.py).
    same rule as live.clip_input (which takes BGR)."""
    h, w = rgb.shape[:2]
    if min(h, w) != SIZE:
        nw, nh = (SIZE, max(SIZE, int(SIZE * h / w))) if w <= h else (max(SIZE, int(SIZE * w / h)), SIZE)
        try:
            from PIL import Image
            rgb = np.asarray(Image.fromarray(np.ascontiguousarray(rgb)).resize((nw, nh), Image.BICUBIC))
        except ImportError:
            import cv2
            rgb = cv2.resize(np.ascontiguousarray(rgb), (nw, nh), interpolation=cv2.INTER_CUBIC)
    h, w = rgb.shape[:2]
    top, left = int(round((h - SIZE) / 2.0)), int(round((w - SIZE) / 2.0))
    x = rgb[top:top + SIZE, left:left + SIZE].astype(np.float32) / 255.0
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def clip_input_file(path):
    """a collected frame file (640x360 jpeg q90 from adswap.collect) -> what tools/skipmap.py's open_clip saw:
    PIL decode + convert("RGB") -> resize the short side to 224 -> center crop. NOT live.preprocess_clip (that
    squashes to 224x224 first: the sports clip head's training frames were squashed, the survivor head's were not)."""
    from PIL import Image
    with Image.open(path) as im:
        return _resize_crop(np.asarray(im.convert("RGB")))


def frame_input(frame_bgr, width=640):
    """a live frame (player.Browser.frame: BGR, already ~640 px wide) -> the same pixels a collected file gives:
    scale to `width` if wider (INTER_AREA, as Browser.frame does), jpeg q90 round trip (adswap.collect's imwrite),
    then the open_clip resize + crop. without the jpeg step the head's p moves a little on every frame."""
    import cv2
    img = frame_bgr
    if img.shape[1] > width:
        img = cv2.resize(img, (width, round(img.shape[0] * width / img.shape[1])), interpolation=cv2.INTER_AREA)
    img = cv2.imdecode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1], cv2.IMREAD_COLOR)
    return _resize_crop(img[:, :, ::-1])


class ClipEncoder:
    """the clip image tower as onnx (input "image" Nx3x224x224 in [0, 1], output "features" Nx512, L2-normalized).
    fp32 or the dynamic int8 from tools/quantize_clip.py: same names and shapes."""

    def __init__(self, onnx_path, threads=2):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        self.sess = ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])
        self.input = self.sess.get_inputs()[0].name

    def __call__(self, x):
        return self.sess.run(None, {self.input: x})[0]

    def files(self, paths, batch=16, progress=None):
        """embeddings of frame files, in order (N x 512 float32). progress(i, n) every batch, if given."""
        out = []
        for i in range(0, len(paths), batch):
            out.append(self(np.concatenate([clip_input_file(p) for p in paths[i:i + batch]])))
            if progress is not None:
                progress(min(i + batch, len(paths)), len(paths))
        return np.concatenate(out).astype(np.float32) if out else np.zeros((0, 512), np.float32)


# ---------- the head ----------

def load_head(path):
    z = np.load(path)
    w, b = np.asarray(z["w"], np.float64).ravel(), float(np.asarray(z["b"]).ravel()[0])
    if w.shape != (512,):
        raise ValueError(f"{path}: w has shape {w.shape}, want (512,) (a tools/skipmap.py fit head)")
    return w, b


def head_proba(F, w, b):
    """P(ad) per row of F (N x 512, or one 512 vector -> a float)."""
    z = np.asarray(F, np.float64) @ w + b
    p = 1 / (1 + np.exp(-z))
    return float(p) if np.ndim(p) == 0 else p


# ---------- the offline map rule ----------

def median_filter(p, k):
    """scipy.ndimage.median_filter(p, k) for 1-d p (its default mode "reflect" = numpy's "symmetric" pad), numpy only."""
    p = np.asarray(p, np.float64)
    if k % 2 == 0:
        raise ValueError("odd k only (scipy's even-k median is a rank pick, not the mean of the middle two)")
    if k <= 1 or len(p) == 0:
        return p.copy()
    lo = k // 2
    q = np.pad(p, (lo, k - 1 - lo), mode="symmetric")
    return np.median(np.lib.stride_tricks.sliding_window_view(q, k), axis=1)


def is_black(gray80x45):
    a = np.asarray(gray80x45, np.float32)
    return bool(a.mean() < 12 and a.std() < 6)


def black_files(paths):
    from PIL import Image
    out = []
    for p in paths:
        with Image.open(p) as im:
            out.append(is_black(np.asarray(im.convert("L").resize((80, 45)))))
    return np.array(out, bool)


def breaks_from(p, t, blk, smooth=SMOOTH, min_break_s=MIN_BREAK_S, snap_s=SNAP_S):
    """per-frame P(ad) p at times t (s) + black-frame flags -> [[start_s, end_s], ...]: median of `smooth` frames > 0.5,
    ad runs lasting >= min_break_s, each edge moved to the nearest black frame within snap_s (breaks start and end
    on black)."""
    t, blk = np.asarray(t, np.float64), np.asarray(blk, bool)
    ad = median_filter(p, smooth) > 0.5
    runs, start = [], None
    for i, v in enumerate(ad):
        if v and start is None:
            start = i
        if (not v or i == len(ad) - 1) and start is not None:
            end = i if not v else i + 1
            if t[end - 1] - t[start] >= min_break_s:
                runs.append([float(t[start]), float(t[end - 1])])
            start = None
    bt = t[blk] if len(blk) else t[:0]

    def snap(x):
        near = bt[np.abs(bt - x) <= snap_s]
        return float(near[np.argmin(np.abs(near - x))]) if len(near) else x
    return [[snap(a), snap(b)] for a, b in runs]


def map_sane(m, min_breaks=3, max_breaks=12, min_ad_min=8.0, max_ad_min=40.0, min_duration_s=1800.0):
    """(ok, why): does a freshly built map look like a network episode? survivor s51 maps: 7-8 breaks, ~25 min of
    ads (end credits + promo count as a break) in ~91 min. a short or broken collection, or a head that went wrong,
    lands outside these bounds and is kept out of the live skipmaps folder for a human to look at."""
    br = m.get("breaks") or []
    ad_min = sum(b - a for a, b in br) / 60
    if (m.get("duration") or 0) < min_duration_s:
        return False, f"only {m.get('duration') or 0:.0f} s collected"
    if not min_breaks <= len(br) <= max_breaks:
        return False, f"{len(br)} breaks"
    if not min_ad_min <= ad_min <= max_ad_min:
        return False, f"{ad_min:.1f} min of ads"
    return True, f"{len(br)} breaks, {ad_min:.1f} min of ads"


# ---------- live: causal smoothing + hysteresis ----------

class ShowDetector:
    """pure and causal (it only ever sees the past): step(t, p) -> (smoothed p, hide).

    smoothed p = median of the last `median` frames' P(ad) (a centered median would need future frames). hide goes
    on when the smoothed p >= enter for enter_s seconds in a row (0 = at once) and off when it is < leave for leave_s
    seconds in a row: two thresholds so a p hovering around one value does not flicker the cover. a gap in time of
    more than gap_s (seek, pause, channel change) clears the window; reset() forgets everything (new program).
    latency at 1 frame per second: the median needs median//2 + 1 ad frames before it flips, so ~3 s with 5."""

    def __init__(self, median=LIVE_MEDIAN, enter=LIVE_ENTER, leave=LIVE_LEAVE, enter_s=0.0, leave_s=0.0, gap_s=5.0):
        if not 0 <= leave <= enter <= 1:
            raise ValueError("need 0 <= leave <= enter <= 1")
        self.median, self.enter, self.leave = max(1, int(median)), enter, leave
        self.enter_s, self.leave_s, self.gap_s = enter_s, leave_s, gap_s
        self.reset()

    def reset(self):
        self.buf, self.last_t, self.hide = [], None, False
        self.p = None
        self._above = self._below = None

    def step(self, t, p):
        if self.last_t is not None and (t - self.last_t > self.gap_s or t < self.last_t):
            self.buf = []
            self._above = self._below = None
        self.last_t = t
        self.buf = (self.buf + [float(p)])[-self.median:]
        # until the window is full the missing frames count as show (0): a fresh start (new program, a seek, the
        # switch into show mode) needs the same median//2 + 1 ad frames as always before it covers
        m = self.p = float(np.median(self.buf + [0.0] * (self.median - len(self.buf))))
        if not self.hide:
            self._above = (self._above if self._above is not None else t) if m >= self.enter else None
            if self._above is not None and t - self._above >= self.enter_s:
                self.hide, self._above = True, None
        else:
            self._below = (self._below if self._below is not None else t) if m < self.leave else None
            if self._below is not None and t - self._below >= self.leave_s:
                self.hide, self._below = False, None
        return m, self.hide


# ---------- live: jump through a break (watching on a delay) ----------

SEEK_BY_JS = """(() => {{ const v = [...document.querySelectorAll('video')].sort((a, b) =>
  b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0]; if (!v) return null;
  const b = v.currentTime; v.currentTime = b + ({d}); return [b, v.currentTime]; }})()"""


def browser_seek_by(browser):
    """seek_by(d) for Jumper: moves the biggest <video> by d seconds, returns (before, after) or None."""
    def seek_by(d):
        r = browser.eval(SEEK_BY_JS.format(d=float(d)))
        return (float(r[0]), float(r[1])) if isinstance(r, list) and len(r) == 2 else None
    return seek_by


class Jumper:
    """watching on a delay: once the cover is up, jump ahead jump_s at a time until the show is back.

    start(t) when the cover goes up: jumps. feed(t, p) for every frame while active: frames within settle_s of a
    jump are ignored (the player is still buffering / showing the old frame), then check_n frames are scored; if
    their median P(ad) >= ad_p it jumps again, else the show is back somewhere inside the last jump: seek back
    back_s and return "landed" (the caller keeps the cover up and lets the normal filter uncover). stops early
    ("landed", no seek back) when a jump does not move the video (live edge, no video) or after max_jumps.
    feed returns None when not active (the caller does its normal thing), "busy" while jumping."""

    def __init__(self, seek_by, jump_s=20.0, back_s=None, settle_s=2.5, check_n=3, ad_p=0.5, max_jumps=30):
        # back_s: on landing, return this far before the last jump's target, plus whatever played while checking.
        # default = jump_s: right back to where the last jump started (still the break), so no show is skipped
        self.seek_by, self.jump_s = seek_by, float(jump_s)
        self.back_s = float(jump_s if back_s is None else back_s)
        self.settle_s, self.check_n, self.ad_p, self.max_jumps = settle_s, int(check_n), ad_p, int(max_jumps)
        self.active, self.jumps, self.total = False, 0, 0
        self._at, self._ps = None, []
        self.last = None   # a short note for status / logs

    def reset(self):
        self.active, self.jumps, self._at, self._ps = False, 0, None, []

    def _jump(self, t):
        try:
            r = self.seek_by(self.jump_s)
        except Exception as e:
            log.warning("show jump: seek failed (%s: %s)", type(e).__name__, e)
            r = None
        if r is None or r[1] - r[0] < self.jump_s * 0.5:
            log.info("show jump: video did not move (%s): live edge? stop jumping", r)
            self.last = "edge"
            return self._land(back=False)
        self.jumps += 1
        self.total += 1
        self._at, self._ps = t, []
        log.info("show jump: +%gs (%.0f -> %.0f), jump %d", self.jump_s, r[0], r[1], self.jumps)
        return "busy"

    def _land(self, back=True, t=None):
        if back and self.back_s > 0:
            played = max(0.0, (t - self._at)) if (t is not None and self._at is not None) else 0.0
            try:
                self.seek_by(-(self.back_s + played))
            except Exception as e:
                log.warning("show jump: seek back failed (%s: %s)", type(e).__name__, e)
        log.info("show jump: landed after %d jump(s)%s", self.jumps, ", back %gs" % self.back_s if back else "")
        self.reset()
        return "landed"

    def start(self, t):
        if self.active:
            return "busy"
        self.active, self.jumps = True, 0
        return self._jump(t)

    def feed(self, t, p):
        if not self.active:
            return None
        if t - self._at < self.settle_s:
            return "busy"
        self._ps.append(float(p))
        if len(self._ps) < self.check_n:
            return "busy"
        if float(np.median(self._ps)) >= self.ad_p:
            if self.jumps >= self.max_jumps:
                log.info("show jump: %d jumps and still ads: stop", self.jumps)
                self.last = "max"
                return self._land(back=False)
            return self._jump(t)
        self.last = "landed"
        return self._land(back=True, t=t)


# ---------- live: which detector is in charge ----------

def pick_mode(control_mode="auto", title="", pattern=None, mapped=False):
    """(mode, why). mode: "map" (a skip map owns the ads: neither detector), "show" (clip + show head), "sports"
    (the normal detector). order: a skip map, then the phone's control.json "mode" ("sports" / "show"), then the
    title of what is playing against `pattern` (a compiled regex), else sports. unknown control values = auto."""
    if mapped:
        return "map", "skip map"
    if control_mode in ("sports", "show"):
        return control_mode, "phone"
    if pattern is not None and title and pattern.search(title):
        return "show", "title"
    return "sports", "default"


TITLE_JS = """(() => { const e = document.querySelector('.ypc-video-title-text');
  return {url: location.href, title: e ? (e.textContent || '').replace(/\\s+/g, ' ').trim() : ''}; })()"""


class ShowMode:
    """live.py's --show-head glue. one object, four hooks:

      extract(base)  wraps the frame -> features call: the sports features are computed as always; in show mode the
                     frame is also scored by clip + head and fed to the ShowDetector (clip only runs in show mode)
      decide(state)  the steer: in show mode the ShowDetector's verdict (BREAK / GAME) replaces the sports state
      idle(t, since) on browser_frames' on_idle: reads the tab's title (TITLE_JS) every title_s seconds
      status()       {"show": {...}} for status.json

    control() -> the control.json dict (or None), mapped() -> a skip map is active. never raises into the loop:
    a failing clip call logs (rate-limited) and that frame keeps the last verdict; after fail_hold_s of failures
    the verdict drops to GAME (never cover on a broken detector)."""

    def __init__(self, encoder, head, detector=None, pattern=DEFAULT_TITLES, browser=None, control=None, mapped=None,
                 title_s=5.0, fail_hold_s=5.0, log_s=10.0, clock=time.monotonic, jumper=None, skip_sports=False):
        self.skip_sports = skip_sports   # opt-in (--show-skip-sports): no sports model in show mode
        self.jumper = jumper   # opt-in (--show-jump-s): jump through breaks when watching on a delay
        self.encoder, (self.w, self.b) = encoder, head
        self.det = detector or ShowDetector()
        self.pattern = re.compile(pattern, re.I) if isinstance(pattern, str) else pattern
        self.browser, self.control, self.mapped = browser, control, mapped
        self.title_s, self.fail_hold_s, self.log_s, self.clock = title_s, fail_hold_s, log_s, clock
        self.title, self.url, self._wid = "", None, None
        self._title_at = None
        self.mode, self.why = "sports", "default"
        self.p_frame = None
        self.ms = None
        self._fail_since = None
        self._last_log = None
        self._lim = RateLimiter(60.0, clock)

    # --- which detector ---
    def refresh_mode(self):
        c = self.control() if self.control is not None else None
        cm = (c or {}).get("mode", "auto")
        mode, why = pick_mode(cm, self.title, self.pattern, bool(self.mapped is not None and self.mapped()))
        if mode != self.mode:
            log.info("show head: %s mode (%s%s)", mode, why, f": {self.title!r}" if why == "title" else "")
            if mode == "show":
                self.det.reset()
            if self.jumper is not None:
                self.jumper.reset()
            self.mode = mode
        self.why = why
        return mode

    def idle(self, t=None, since=None):
        now = self.clock()
        if self.browser is None or (self._title_at is not None and now - self._title_at < self.title_s):
            return
        self._title_at = now
        try:
            r = self.browser.eval(TITLE_JS) or {}
        except Exception as e:
            if self._lim.allow("title") is not None:
                log.warning("show head: title read failed (%s: %s)", type(e).__name__, e)
            return
        self.set_title(r.get("title") or "", r.get("url"))

    def set_title(self, title, url=None):
        wid = watch_id(url)
        if wid != self._wid:
            self._wid = wid
            self.det.reset()   # another program: start the smoothing over
            if self.jumper is not None:
                self.jumper.reset()
        self.title, self.url = str(title)[:200], url
        self.refresh_mode()

    # --- scoring ---
    def score(self, t, frame_bgr):
        """one frame in show mode: clip + head + the causal filter. returns the smoothed p, or None on failure."""
        try:
            t0 = time.perf_counter()
            f = self.encoder(frame_input(frame_bgr))[0]
            self.ms = (time.perf_counter() - t0) * 1e3
            self.p_frame = head_proba(f, self.w, self.b)
            if self.jumper is not None and self.jumper.active:
                self._fail_since = None
                if self.jumper.feed(t, self.p_frame) == "landed":
                    self._landed(t)
                return self.det.p
            before = self.det.hide
            m, hide = self.det.step(t, self.p_frame)
            self._fail_since = None
            if hide and not before and self.jumper is not None:
                if self.jumper.start(t) == "landed":
                    self._landed(t)
            if hide != before:
                log.info("t=%8.2f show head: %s (p=%.2f smoothed %.2f)", t, "AD -> cover" if hide else "show -> uncover",
                         self.p_frame, m)
            elif self._last_log is None or t - self._last_log >= self.log_s:
                self._last_log = t
                log.info("t=%8.2f show head p=%.2f smoothed %.2f hide=%d clip %.0f ms", t, self.p_frame, m, hide, self.ms)
            return m
        except Exception as e:
            self._fail_since = t if self._fail_since is None else self._fail_since
            if self._lim.allow("score") is not None:
                log.error("show head: scoring failed (%s: %s)", type(e).__name__, e)
            if t - self._fail_since >= self.fail_hold_s and self.det.hide:
                log.error("show head: failing for %.0fs: verdict to show (no cover)", t - self._fail_since)
                self.det.hide = False
            return None

    def _landed(self, t):
        """after jumping: keep the cover up, the window full of ad, so it takes the usual median//2 + 1 show frames
        to uncover (the frames right after the seek back may be stale or still ad)."""
        d = self.det
        d.buf, d.hide, d.last_t, d._above, d._below = [1.0] * d.median, True, t, None, None

    def extract(self, base):
        """wrap live.py's extractor: sports features always (its filter keeps its state), show scoring in show mode."""
        last = {"feat": None}

        def run(frame_bgr, t=None):
            show = self.refresh_mode() == "show"
            if show and self.skip_sports and last["feat"] is not None:
                feat = last["feat"]     # show mode decides: don't spend cpu on the sports model (its verdict is unused)
            else:
                feat = last["feat"] = base(frame_bgr)
            if show:
                self.score(self.clock() if t is None else t, frame_bgr)
            return feat
        run.timings = None
        return run

    def decide(self, state):
        """the state to show: the show verdict in show mode, else the sports state untouched."""
        if self.mode != "show":
            return state
        return BREAK if self.det.hide else GAME

    def status(self):
        return {"show": {"mode": self.mode, "why": self.why, "title": self.title,
                         "p_frame": None if self.p_frame is None or self.mode != "show" else round(self.p_frame, 3),
                         "p": None if self.det.p is None or self.mode != "show" else round(self.det.p, 3),
                         "hide": self.det.hide if self.mode == "show" else None,
                         "enter": self.det.enter, "leave": self.det.leave,
                         "clip_ms": None if self.ms is None else round(self.ms),
                         "jump": None if self.jumper is None else {"active": self.jumper.active,
                                                                    "jumps": self.jumper.jumps,
                                                                    "total": self.jumper.total}}}
