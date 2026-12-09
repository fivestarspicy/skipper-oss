"""opt-in (live.py --save-label-features): keep the feature vectors behind the phone remote's train-mode taps, so
tools/refit.py can refit the detector head on them. numbers only: never a frame, an image or audio.

  per tick    on_tick(Tick) appends (wall time, the exact vector the detector consumed, the head's own probs, p_ad,
              hide, state) to a short in-memory ring (RING_S seconds). that is all the loop pays: a lock + a deque append.
  per second  a background thread tails <state-dir>/marks.jsonl (only lines added after start) and, for each
              "ad" / "not_ad" tap (not src "review": the remote's morning-after verdicts are about a past cover),
              copies the ring rows whose wall time is in [tap - window_s, tap] (default 5 s: the
              seconds the person was looking at when they decided; ticks after the tap are not used because the
              override the tap starts changes what is on screen / how the person reacts). the mark is held GRACE_S
              (the remote's 30 s undo + 5 s) and then written as one shard; an "undo" line inside that time drops it, a
              later one (or one after a restart) is appended to label_features/undo.jsonl for refit.py to apply.
  shards      <state-dir>/label_features/<local time>-<ms>-<kind>.npz, written to a tmp name then renamed:
                X (n, dim) float32   the vectors (for --ctx: the 576-d mobilenet tick the ctx head scored)
                lag (n,)             tap wall time - tick wall time (s, >= 0): refit can narrow the window later
                tick_wall, tick_t, probs (n, 3: GAME, STUDIO, AD of the old head), p_ad, hide, state
                mark_ts, kind, src ("remote" = a correction, "remote-confirm" = agreed with the detector), mark (json line),
                window_s, version
              ~12 KB a tap. stops writing (one ERROR line) under MIN_FREE_GB free or past MAX_MB in the folder.

never blocks or slows the tick and never raises into the loop: any error is logged (at most once a minute per kind)
and that tick / tap is dropped. what refit.py makes of the shards: see its docstring and pi/README.
"""
import json
import logging
import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from adswap.guards import RateLimiter

log = logging.getLogger("adswap.labelcap")

FEATURE_DIR = "label_features"
UNDO_FILE = "undo.jsonl"
WINDOW_S = 5.0
RING_S = 60.0
GRACE_S = 35.0       # remote.UNDO_S (30) + margin
MIN_FREE_GB = 1.0
MAX_MB = 500.0
VERSION = 1
KINDS = ("ad", "not_ad")
LATE_SRCS = ("review",)   # marks about an earlier time (the remote's morning-after review), never about the last seconds


class LabelCapture:
    def __init__(self, state_dir, window_s=WINDOW_S, ring_s=RING_S, grace_s=GRACE_S, poll_s=1.0, wall=time.time,
                 clock=time.monotonic, threaded=True, min_free_gb=MIN_FREE_GB, max_mb=MAX_MB, from_start=False):
        if not 0 < window_s <= ring_s:
            raise ValueError("window_s must be > 0 and <= ring_s")
        self.dir = Path(state_dir)
        self.out = self.dir / FEATURE_DIR
        self.marks = self.dir / "marks.jsonl"
        self.window_s, self.grace_s, self.poll_s = float(window_s), float(grace_s), float(poll_s)
        self.wall, self.min_free_gb, self.max_mb = wall, min_free_gb, max_mb
        self.ring = deque(maxlen=int(ring_s) + 4)   # one row per tick (ticks are 1 s apart whatever --fps is)
        self._lock = threading.Lock()
        self._err = RateLimiter(60.0, clock)
        self.pending = {}        # mark ts -> (mark, rows)
        self.written = {}        # mark ts -> shard path (this run)
        self.saved = self.dropped = self.undone = self.missed = 0
        self.full = False
        # only taps made from now on: older ones have no vectors in the ring anyway
        self.offset = 0 if from_start else _size(self.marks)
        self._buf = b""
        self._stop = threading.Event()
        self._thread = None
        if threaded:
            self._thread = threading.Thread(target=self._loop, name="adswap-labelcap", daemon=True)
            self._thread.start()

    # ---------- tick side (the loop's thread): cheap, never raises ----------

    def on_tick(self, k):
        try:
            feat = getattr(k, "feat", None)
            if feat is None:
                return
            row = (float(self.wall()), float(k.t), np.asarray(feat, np.float32).ravel(),
                   np.asarray(k.probs, np.float32).ravel()[:3], float(k.p_ad), bool(k.hide), str(k.state))
            with self._lock:
                self.ring.append(row)
        except Exception as e:
            self._log_err("tick", "label features: tick dropped (%s: %s)", type(e).__name__, e)

    def window(self, ts):
        """the ring rows a tap at wall time ts labels: [ts - window_s, ts]."""
        with self._lock:
            rows = list(self.ring)
        return [r for r in rows if ts - self.window_s <= r[0] <= ts]

    # ---------- background side ----------

    def _loop(self):
        while not self._stop.wait(self.poll_s):
            self.poll_safe()

    def poll_safe(self):
        try:
            self.poll()
        except Exception as e:
            self._log_err("poll", "label features: poll failed (%s: %s); retrying", type(e).__name__, e)

    def poll(self, force=False):
        for m in self.new_marks():
            self.on_mark(m)
        self.commit(force)

    def new_marks(self):
        """complete lines appended to marks.jsonl since the last call (a half-written last line waits)."""
        size = _size(self.marks)
        if size < self.offset:   # truncated / replaced: start over from its top (written ts are skipped below)
            log.warning("label features: marks.jsonl got shorter, reading it from the start")
            self.offset, self._buf = 0, b""
        if size == self.offset:
            return []
        with open(self.marks, "rb") as f:
            f.seek(self.offset)
            data = f.read(size - self.offset)
        self.offset += len(data)
        data = self._buf + data
        lines = data.split(b"\n")
        self._buf = lines.pop()   # b"" after a complete line
        out = []
        for line in lines:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict):
                out.append(m)
        return out

    def on_mark(self, m):
        kind, ts = m.get("kind"), m.get("ts")
        if kind == "undo":
            u = m.get("undo_ts")
            if u in self.pending:
                del self.pending[u]
                self.undone += 1
                log.info("label features: tap at %s undone, not saved", _hms(u))
            elif u in self.written:
                self._tombstone(u, m)
            return
        if kind not in KINDS or not isinstance(ts, (int, float)) or ts in self.pending or ts in self.written:
            return
        if m.get("src") in LATE_SRCS:   # a verdict on a past cover (remote review): the ring holds what is on now
            return
        rows = self.window(ts)
        if not rows:
            self.missed += 1
            self._log_err("missed", "label features: no ticks in the %g s before the tap at %s (no frames then?); "
                          "tap not saved", self.window_s, _hms(ts))
            return
        self.pending[ts] = (m, rows)

    def commit(self, force=False):
        now = self.wall()
        for ts in sorted(self.pending):
            if force or now - ts >= self.grace_s:
                m, rows = self.pending.pop(ts)
                try:
                    p = self._write(m, rows)
                except Exception as e:
                    self.dropped += 1
                    self._log_err("write", "label features: shard write failed (%s: %s); tap dropped", type(e).__name__, e)
                    continue
                if p is None:
                    self.dropped += 1
                    continue
                self.written[ts] = p
                self.saved += 1
                log.info("label features: saved %s tap at %s (%d s of vectors) -> %s", m.get("kind"), _hms(ts), len(rows),
                         p.name)

    def _room(self):
        self.out.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.out).free / 1e9
        used = sum(f.stat().st_size for f in self.out.glob("*.npz")) / 1e6
        if free < self.min_free_gb or used > self.max_mb:
            if not self.full:
                log.error("label features: not saving (%.1f GB free, %.0f MB in %s; limits %g GB / %g MB)",
                          free, used, self.out, self.min_free_gb, self.max_mb)
            self.full = True
            return False
        self.full = False
        return True

    def _write(self, m, rows):
        if not self._room():
            return None
        ts = float(m["ts"])
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts)) + f"-{int(ts * 1000) % 1000:03d}-{m['kind']}"
        path, i = self.out / f"{name}.npz", 1
        while path.exists():   # never overwrite
            path, i = self.out / f"{name}.{i}.npz", i + 1
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        wall = np.array([r[0] for r in rows])
        with open(tmp, "wb") as f:
            np.savez(f, X=np.stack([r[2] for r in rows]), lag=ts - wall, tick_wall=wall,
                     tick_t=np.array([r[1] for r in rows]), probs=np.stack([r[3] for r in rows]),
                     p_ad=np.array([r[4] for r in rows]), hide=np.array([r[5] for r in rows]),
                     state=np.array([r[6] for r in rows]), mark_ts=np.float64(ts), kind=np.array(m["kind"]),
                     src=np.array(str(m.get("src") or "remote")), mark=np.array(json.dumps(m)),
                     window_s=np.float64(self.window_s), version=np.int64(VERSION))
        os.replace(tmp, path)
        return path

    def _tombstone(self, u, m):
        try:
            with open(self.out / UNDO_FILE, "a") as f:
                f.write(json.dumps({"undo_ts": u, "ts": m.get("ts"), "shard": self.written[u].name}) + "\n")
            self.undone += 1
            log.info("label features: tap at %s undone after it was saved; noted in %s", _hms(u), UNDO_FILE)
        except Exception as e:
            self._log_err("undo", "label features: could not note an undo (%s: %s)", type(e).__name__, e)

    def close(self):
        """stop the thread, read the last taps, write what is pending (an undo after this is caught by refit.py
        --marks). never raises."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            self.poll(force=True)
        except Exception as e:
            self._log_err("poll", "label features: final flush failed (%s: %s)", type(e).__name__, e)
        log.info("label features: %d taps saved, %d undone, %d without ticks, %d dropped", self.saved, self.undone,
                 self.missed, self.dropped)

    def _log_err(self, key, fmt, *args):
        n = self._err.allow(key)
        if n is not None:
            log.error(fmt + ("; %d more since" % n if n else ""), *args)


def _size(p):
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _hms(ts):
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError):
        return str(ts)


def from_args(a, pipeline):
    """live.py --save-label-features: a LabelCapture, or None (flag off, or no --state-dir: logged, live runs on)."""
    if not getattr(a, "save_label_features", False):
        return None
    if not getattr(a, "state_dir", None):
        log.error("--save-label-features needs --state-dir (where the remote writes marks.jsonl): label features OFF")
        return None
    try:
        cap = LabelCapture(a.state_dir, window_s=getattr(a, "label_window_s", WINDOW_S))
    except Exception as e:
        log.error("label features OFF: %s: %s", type(e).__name__, e)
        return None
    pipeline.keep_feat = True
    log.info("label features: on, %g s before each tap -> %s", cap.window_s, cap.out)
    return cap
