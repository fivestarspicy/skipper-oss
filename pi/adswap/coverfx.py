"""pure helpers for cover.py --fx (fades, an image folder, the break clock, the train-mode peek). no gtk here,
so it is tested on any machine (tests/test_coverfx.py)."""
import os
import random

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
FADE_IN_S = 0.35     # quick: the ad is already on screen
FADE_OUT_S = 0.8     # slow: the game eases back in
PEEK_MAX_AGE_S = 6.0


def list_images(path):
    """a file, or every image in a folder (sorted). [] if nothing usable."""
    if os.path.isdir(path):
        return [os.path.join(path, f) for f in sorted(os.listdir(path))
                if f.lower().endswith(IMAGE_EXT) and not f.startswith(".")]
    return [path] if os.path.isfile(path) else []


class ImageCycle:
    """one image per break: shuffled, every image once before any repeats, never the same twice in a row."""

    def __init__(self, paths, rng=None):
        if not paths:
            raise ValueError("no images")
        self.paths, self.rng, self.bag, self.last = list(paths), rng or random.Random(), [], None

    def next(self):
        if not self.bag:
            self.bag = self.paths[:]
            self.rng.shuffle(self.bag)
            if len(self.bag) > 1 and self.bag[-1] == self.last:   # popped from the end
                self.bag[0], self.bag[-1] = self.bag[-1], self.bag[0]
        self.last = self.bag.pop()
        return self.last


def smoothstep(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


class Fader:
    """alpha 0..1 easing toward a target. set(True/False, now); value(now); done(now)."""

    def __init__(self, fade_in=FADE_IN_S, fade_out=FADE_OUT_S):
        self.fade_in, self.fade_out = fade_in, fade_out
        self.target, self.start, self.t0 = False, 0.0, 0.0

    def set(self, up, now):
        if up == self.target:
            return
        self.start, self.t0, self.target = self.value(now), now, up

    def _dur(self):
        full = self.fade_in if self.target else self.fade_out
        return full * abs((1.0 if self.target else 0.0) - self.start)   # a half-done fade takes half as long

    def value(self, now):
        end = 1.0 if self.target else 0.0
        d = self._dur()
        if d <= 0:
            return end
        return self.start + (end - self.start) * smoothstep((now - self.t0) / d)

    def done(self, now):
        return now - self.t0 >= self._dur()


def peek_rect(w, h):
    """top-right corner, 16:9, ~28% of the width: (x, y, pw, ph)."""
    pw = int(w * 0.28)
    ph = int(pw * 9 / 16)
    m = int(h * 0.04)
    return w - pw - m, m, pw, ph


def fmt_clock(s):
    s = max(0, int(s))
    return "%d:%02d" % (s // 60, s % 60)


def peek_fresh(mtime, now, max_age=PEEK_MAX_AGE_S):
    return mtime is not None and 0 <= now - mtime <= max_age


def caption(elapsed_s, tally=""):
    """bottom-left line over the image: 'ad break 1:23', then the ad count if there is one."""
    return "ad break " + fmt_clock(elapsed_s) + ("  ·  " + tally if tally else "")


def thresholds(status):
    """(enter, leave) from status.json, the detector's defaults if live.py is older."""
    s = status or {}
    en, lv = s.get("enter"), s.get("leave")
    return (en if isinstance(en, (int, float)) else 0.6), (lv if isinstance(lv, (int, float)) else 0.3)


def unsure(status):
    """between the uncover and cover lines, or this frame alone disagrees hard with the smoothed guess."""
    s = status or {}
    p, pf = s.get("p_ad"), s.get("p_frame")
    if not isinstance(p, (int, float)):
        return False
    en, lv = thresholds(s)
    f = pf[2] if isinstance(pf, list) and len(pf) == 3 else None
    return lv < p < en or (f is not None and abs(f - p) > 0.5)


def train_line(status):
    """under the peek: the detector's confidence, so a wrong cover is obvious at a glance."""
    p = (status or {}).get("p_ad")
    conf = ("  ·  ad %d%%" % round(100 * p)) if isinstance(p, (int, float)) else ""
    tail = "  ·  unsure: tap the phone" if unsure(status) else "  ·  wrong? tap the phone"
    return "train" + conf + tail
