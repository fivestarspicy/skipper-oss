"""live-path guards (live-readiness fixes round 2). nothing here is imported by the collector.

  RespawningCover  player route: restart cover.py when it dies (bounded, with backoff); give up cleanly after N
  StaleFeedGuard   opt-in (--stale-feed-s): a frozen or black capture is "no feed", not a verdict
  RateLimiter / RateLimitFilter / setup_logging   repetitive error lines and a capped log file
cv2 and onnxruntime are not needed: the logic is numpy / stdlib only so the tests run anywhere.
"""
import logging
import sys
import time
from logging.handlers import RotatingFileHandler

import numpy as np

log = logging.getLogger("adswap.guards")


class CoverFatal(Exception):
    """cover.py keeps dying and cannot be brought back: stop, with the sound restored (live.main handles it)."""


# ---------- cover.py respawn (player route) ----------

class RespawningCover:
    """wraps player.Cover with the same to_pi / to_tv / close, so live.Actuator can drive it.

    if the overlay process is dead when a cover is wanted (or dies while one is up, see watch()), start a new one.
    every death or failed start counts as an incident; the next start waits base_s * 2**k (cap_s), never blocking
    the loop (to_pi just reports failure meanwhile and Actuator retries). a respawned cover that stays alive for
    stable_s clears the count. at max_fails incidents CoverFatal is raised: live.main takes the sound back and
    exits non-zero, so systemd restarts the whole thing. normal cover timing is untouched: a healthy cover.py
    is never touched by this class."""

    def __init__(self, factory, max_fails=5, base_s=1.0, cap_s=30.0, stable_s=60.0, clock=time.monotonic):
        self.factory, self.max_fails, self.base_s, self.cap_s, self.stable_s = factory, max_fails, base_s, cap_s, stable_s
        self.clock = clock
        self.cover = factory()
        self.fails = 0
        self.respawns = 0
        self.wanted_up = False
        self._born = clock()
        self._next_try = 0.0
        self._dead_noted = False

    def _dead(self) -> bool:
        proc = getattr(self.cover, "proc", None)
        return proc is not None and proc.poll() is not None

    def _incident(self, why):
        self.fails += 1
        log.error("cover.py %s (incident %d/%d)", why, self.fails, self.max_fails)
        if self.fails >= self.max_fails:
            raise CoverFatal(f"cover.py failed {self.fails} times in a row")
        self._next_try = self.clock() + (0.0 if why == "died" else min(self.cap_s, self.base_s * 2 ** (self.fails - 1)))

    def ensure(self) -> bool:
        """True if an overlay process is running (respawning it if due). may raise CoverFatal."""
        now = self.clock()
        if not self._dead():
            if self.fails and now - self._born >= self.stable_s:
                log.info("cover.py stable for %.0fs: failure count cleared", now - self._born)
                self.fails = 0
            return True
        if not self._dead_noted:
            self._dead_noted = True
            self._incident("died")
        if now < self._next_try:
            return False
        try:
            self.cover = self.factory()
        except Exception as e:
            self._incident(f"restart failed: {e}")
            return False
        self._born, self._dead_noted = self.clock(), False
        self.respawns += 1
        log.warning("cover.py restarted (respawn #%d)", self.respawns)
        return True

    def to_pi(self):
        t = self.clock()
        if not self.ensure():
            return False, self.clock() - t   # no overlay, nothing to cover with; Actuator retries
        res = self.cover.to_pi()
        self.wanted_up = bool(res[0]) or self.wanted_up
        return res

    def to_tv(self):
        res = self.cover.to_tv()   # a dead process is already 'down'; this just gives the sound back
        if res[0]:
            self.wanted_up = False
        return res

    def relayout(self):
        fn = getattr(self.cover, "relayout", None)
        if fn is not None and not self._dead():
            fn()

    def watch(self):
        """call once per tick: a cover that is supposed to be up but whose process died is brought back."""
        if not self.wanted_up:
            return
        was_dead = self._dead()
        if self.ensure() and was_dead:
            self.cover.to_pi()   # show it again (and re-mute)

    def close(self):
        self.cover.close()


# ---------- frozen / black capture ----------

class StaleFeedGuard:
    """is the capture still showing a live picture? update() per frame -> reason ('frozen', 'black') or None.
    frozen = the picture has not changed (mean abs difference of a coarse grayscale grid < diff_eps, out of 255)
    for limit_s; black = mean luma below black_luma for limit_s. a changing picture clears both at once."""

    def __init__(self, limit_s, diff_eps=0.5, black_luma=8.0):
        self.limit_s, self.diff_eps, self.black_luma = limit_s, diff_eps, black_luma
        self._prev = None
        self._shape = None
        self._changed_t = None
        self._bright_t = None

    @staticmethod
    def _small(frame):
        a = np.asarray(frame, np.float32)
        if a.ndim >= 2:
            a = a[::max(1, a.shape[0] // 36), ::max(1, a.shape[1] // 64)]
            if a.ndim == 3:
                a = a.mean(axis=2)
        return a

    def update(self, t, frame):
        shape = np.shape(frame)
        s = self._small(frame)
        if self._prev is None or shape != self._shape or s.shape != self._prev.shape or float(np.abs(s - self._prev).mean()) >= self.diff_eps:
            self._changed_t = t
        self._prev, self._shape = s, shape
        if self._bright_t is None or float(s.mean()) >= self.black_luma:
            self._bright_t = t
        if t - self._bright_t >= self.limit_s:
            return "black"
        if t - self._changed_t >= self.limit_s:
            return "frozen"
        return None


# ---------- log volume ----------

class RateLimiter:
    def __init__(self, interval_s, clock=time.monotonic):
        self.interval_s, self.clock = interval_s, clock
        self._last: dict = {}
        self._skipped: dict = {}

    def allow(self, key) -> int | None:
        """None = suppress; otherwise the number of calls suppressed since the last allowed one (0 the first time)."""
        now = self.clock()
        last = self._last.get(key)
        if last is not None and now - last < self.interval_s:
            self._skipped[key] = self._skipped.get(key, 0) + 1
            return None
        self._last[key] = now
        return self._skipped.pop(key, 0)


class RateLimitFilter(logging.Filter):
    """lets WARNING and above through at most once per interval per (logger, level, message template);
    the next one that gets through says how many were left out. info lines are never touched."""

    def __init__(self, interval_s=60.0, clock=time.monotonic):
        super().__init__()
        self.limiter = RateLimiter(interval_s, clock)

    def filter(self, record):
        if record.levelno < logging.WARNING:
            return True
        n = self.limiter.allow((record.name, record.levelno, str(record.msg)))
        if n is None:
            return False
        if n:
            record.msg, record.args = f"{record.getMessage()} [{n} similar suppressed]", ()
        return True


def setup_logging(fmt, rate_s=60.0, log_file=None, max_bytes=5_000_000, backups=3, level=logging.INFO, stream=None):
    """stdout (journald) plus an optional size-capped file (max_bytes * (backups + 1) on disk at most)."""
    handlers = [logging.StreamHandler(stream or sys.stdout)]
    if log_file:
        handlers.append(RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backups))
    for h in handlers:
        h.setFormatter(fmt)
        if rate_s > 0:
            h.addFilter(RateLimitFilter(rate_s))
    logging.basicConfig(level=level, handlers=handlers, force=True)
    return handlers
