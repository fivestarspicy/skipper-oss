"""opt-in (live.py --player --skip-maps DIR): skip the ad breaks of a dvr recording using a precomputed skip map.

  DIR/<watch_id>.json   from tools/skipmap.py: {"watch_id", "duration", "breaks": [[start_s, end_s], ...], ...}

  MapStore     the maps in DIR, keyed by watch id. re-read when a file in DIR changes (checked every ~2 s) or every
               30 s, so a map dropped in mid-episode is picked up. a malformed file is logged once and ignored
  SkipDecider  pure: fed (url, video_t, paused, now) per poll, says "seek to X" or None. the rules are in step()
  SkipPlayback the glue live.py hangs on browser_frames' on_idle: polls the tab (player.STATE_JS, ~2x a second),
               asks the decider, puts the cover up, seeks (player.seek: the biggest <video>'s currentTime, as the
               phone remote does) and holds the cover ~1.5 s so no ad frame or sound leaks while the seek lands.
               then the detector's normal cover / mute logic takes over again (it keeps running the whole time, as
               the fallback for breaks a map missed). never raises into the loop.

maps are ~2 s accurate (tools/skipmap.py), hence the margins: skip from start-0.5 to end-1.5, land on end+0.5.
"""
import json
import logging
import time
from pathlib import Path

from adswap import player
from adswap.guards import RateLimiter
from adswap.recorder import watch_id
from adswap.state import BREAK, GAME

log = logging.getLogger("adswap.skip")

LEAD_S = 0.5       # start skipping this long before a break's start
TAIL_S = 1.5       # stop skipping this long before its end (a seek that close is not worth it)
LAND_S = 0.5       # land this far after the end
DEBOUNCE_S = 3.0   # the same break is not skipped again within this (the seek takes a moment to land)
END_GAP_S = 2.0    # never seek closer than this to the end of the recording
BACK_JUMP_S = 1.0  # video_t going back by more than this = the user seeked backward
MERGE_GAP_S = 2.0  # breaks closer than this are one break (a skip landing inside the next one is a wasted seek)


# ---------- maps ----------

def parse_map(m):
    """a skip-map dict -> {"watch_id", "duration", "breaks": sorted, merged [(a, b)]}. raises ValueError if bad."""
    if not isinstance(m, dict):
        raise ValueError("not a json object")
    wid = m.get("watch_id")
    if not isinstance(wid, str) or not wid:
        raise ValueError("no watch_id")
    dur = m.get("duration")
    if not isinstance(dur, (int, float)) or isinstance(dur, bool) or not dur > 0:
        raise ValueError(f"bad duration {dur!r}")
    raw = m.get("breaks")
    if not isinstance(raw, list):
        raise ValueError("breaks is not a list")
    br = []
    for b in raw:
        if (not isinstance(b, (list, tuple)) or len(b) != 2
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in b) or not 0 <= b[0] < b[1]):
            raise ValueError(f"bad break {b!r}")
        br.append((float(b[0]), float(b[1])))
    merged = []
    for a, b in sorted(br):
        if merged and a - merged[-1][1] < MERGE_GAP_S:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return {"watch_id": wid, "duration": float(dur), "breaks": merged}


class MapStore:
    """the maps in `folder`. get(watch_id) re-reads them when a *.json file appeared / changed / went away (stat
    checked at most every check_s) or every reload_s anyway. never raises."""

    def __init__(self, folder, check_s=2.0, reload_s=30.0, clock=time.monotonic):
        self.dir = Path(folder).expanduser()
        self.check_s, self.reload_s, self.clock = check_s, reload_s, clock
        self.maps = {}
        self._sig = None
        self._checked_at = self._loaded_at = None
        self._bad = set()     # (name, mtime) already logged as malformed
        self._lim = RateLimiter(60.0, clock)

    def _signature(self):
        return tuple(sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in self.dir.glob("*.json")))

    def refresh(self, force=False):
        now = self.clock()
        if not force and self._checked_at is not None and now - self._checked_at < self.check_s:
            return
        self._checked_at = now
        try:
            if not self.dir.is_dir():
                raise FileNotFoundError("no such folder")
            sig = self._signature()
        except OSError as e:
            if self._lim.allow("dir") is not None:
                log.warning("skip maps: cannot list %s (%s)", self.dir, e)
            return
        if not force and sig == self._sig and now - self._loaded_at < self.reload_s:
            return
        self._load(sig, now)

    def _load(self, sig, now):
        maps = {}
        for name, mtime, _ in sig:
            try:
                m = parse_map(json.loads((self.dir / name).read_text()))
                maps[m["watch_id"]] = m
            except Exception as e:
                if (name, mtime) not in self._bad:
                    self._bad.add((name, mtime))
                    log.warning("skip maps: ignoring %s (%s: %s)", name, type(e).__name__, e)
        if set(maps) != set(self.maps):
            log.info("skip maps: %d in %s", len(maps), self.dir)
        self.maps, self._sig, self._loaded_at = maps, sig, now

    def get(self, wid):
        self.refresh()
        return self.maps.get(wid) if wid else None


# ---------- the decision ----------

class SkipDecider:
    """pure. step(url, video_t, paused, now, duration=None) -> the time to seek to, or None. `maps` has get(wid).

      - no map for this url's watch id, no video_t, or paused: nothing (paused still tracks video_t)
      - video_t in [start - LEAD_S, end - TAIL_S) of a break -> seek to end + LAND_S, clamped to duration - END_GAP_S
        (the map's duration, or the video's if shorter); a target not ahead of video_t = nothing
      - a backward jump (the user seeked back) that lands in a break: that break is left alone until video_t leaves
        [start - LEAD_S, end). same for a break whose clamped target is still inside it (a break at the very end)
      - the same break is not skipped again within DEBOUNCE_S of `now` (the seek has not landed yet)
    state is per watch id: a new id starts over."""

    def __init__(self, maps):
        self.maps = maps
        self._wid = None
        self._reset(None)

    def _reset(self, wid):
        self._wid, self._last_t = wid, None
        self.respected = set()     # break indexes the user seeked back into
        self.fired_at = {}         # break index -> now of the last skip
        self.skipped = set()       # break indexes skipped at least once (for "skipped k of n")
        self.map = None

    def step(self, url, video_t, paused, now, duration=None):
        wid = watch_id(url)
        if wid != self._wid:
            self._reset(wid)
        m = self.map = self.maps.get(wid) if wid else None
        if m is None or not isinstance(video_t, (int, float)):
            return None
        t, last = float(video_t), self._last_t
        self._last_t = t
        br = m["breaks"]
        for i in list(self.respected):
            a, b = br[i] if i < len(br) else (0.0, 0.0)
            if not a - LEAD_S <= t < b:
                self.respected.discard(i)
        hit = next((i for i, (a, b) in enumerate(br) if a - LEAD_S <= t < b - TAIL_S), None)
        if hit is None:
            return None
        if last is not None and t < last - BACK_JUMP_S:
            self.respected.add(hit)
        if paused or hit in self.respected:
            return None
        if hit in self.fired_at and now - self.fired_at[hit] < DEBOUNCE_S:
            return None
        dur = m["duration"]
        if isinstance(duration, (int, float)) and 0 < duration < dur:   # NaN / inf (live edge) fail the test
            dur = float(duration)
        target = min(br[hit][1] + LAND_S, dur - END_GAP_S)
        if target <= t:
            return None
        self.fired_at[hit] = now
        self.skipped.add(hit)
        if target < br[hit][1] - TAIL_S:   # clamped back into the break: one seek, then leave it alone
            self.respected.add(hit)
        return target

    def status(self):
        """{"breaks": n, "skipped": k} for the current watch id, or None (no map)."""
        if self.map is None:
            return None
        return {"breaks": len(self.map["breaks"]), "skipped": len(self.skipped)}


# ---------- the glue ----------

class SkipPlayback:
    """live.py's --skip-maps hook. idle(t, since_frame) goes on browser_frames' on_idle; holding() says whether a
    skip's cover hold is on (live.py makes the per-tick decision BREAK meanwhile, and steer.Steering does the same
    between ticks). show() = what the rest of the loop wants on screen after a hold (None = leave it to the next
    tick / steer.Steering). allowed() False = no skipping (adswap switched off); cover_ok() False = seek without
    raising the cover (an override says show the tv). on_event(kind, **fields) = the recorder's events (optional)."""

    def __init__(self, decider, browser, actuator, show=None, allowed=None, cover_ok=None, on_event=None, every=0.5,
                 hold_s=1.5, error_wait_s=5.0, clock=time.monotonic):
        self.decider, self.browser, self.actuator = decider, browser, actuator
        self.show, self.allowed, self.cover_ok, self.on_event = show, allowed, cover_ok, on_event
        self.every, self.hold_s, self.error_wait_s, self.clock = every, hold_s, error_wait_s, clock
        self.hold_until = None
        self.raised = False        # the cover is up because of us (take it down after the hold if nobody wants it)
        self.t = 0.0               # the loop's time (what the actuator is stamped with)
        self._next = None
        self._lim = RateLimiter(60.0, clock)

    def mapped(self):
        """the tab plays a recording that has a skip map (the map, not the detector, decides about ads then)"""
        return self.decider.map is not None

    def holding(self):
        return self.hold_until is not None and self.clock() < self.hold_until

    def status(self):
        return self.decider.status()

    def idle(self, t=None, since_frame=None):
        try:
            if t is not None:
                self.t = t
            self._release()
            now = self.clock()
            if self._next is not None and now < self._next:
                return
            self._next = now + self.every
            self._poll(now)
        except Exception as e:
            self._next = self.clock() + self.error_wait_s   # devtools down: do not reconnect every half second
            if self._lim.allow("idle") is not None:
                log.warning("skip: poll failed (%s: %s)", type(e).__name__, e)

    def _release(self):
        if not self.raised or self.holding():
            return
        self.hold_until, self.raised = None, False
        want = self.show() if self.show is not None else None
        if want == GAME and self.actuator.tv_shows == BREAK:
            self.actuator.apply(GAME, self.t)

    def _poll(self, now):
        if self.allowed is not None and not self.allowed():
            return
        s = self.browser.eval(player.STATE_JS) or {}
        target = self.decider.step(s.get("url"), s.get("t"), bool(s.get("paused")), now, s.get("d"))
        if target is None:
            return
        st = self.decider.status() or {}
        frm = float(s["t"])
        if self.actuator.tv_shows != BREAK and (self.cover_ok is None or self.cover_ok()):
            res = self.actuator.apply(BREAK, self.t)
            self.raised = bool(res and res[1])
        self.hold_until = now + self.hold_s
        ok = player.seek(self.browser, target)
        log.info("skip: ad break %s at %s -> seek to %s%s (skipped %d of %d)", _mmss(frm), self.decider._wid,
                 _mmss(target), "" if ok else " FAILED: no video", st.get("skipped", 0), st.get("breaks", 0))
        if self.on_event is not None:
            try:
                self.on_event("skip", watch_id=self.decider._wid, video_t=round(frm, 2), to=round(target, 2),
                              ok=bool(ok), skipped=st.get("skipped"), breaks=st.get("breaks"))
            except Exception as e:
                if self._lim.allow("event") is not None:
                    log.warning("skip: recorder event failed: %s", e)


def _mmss(t):
    return "%d:%02d" % (t // 60, t % 60)


def status_line(s):
    """one short line for the phone remote from status.json's "skipmap" ({"breaks", "skipped"} or None)."""
    if not isinstance(s, dict) or not s.get("breaks"):
        return None
    n, k = int(s["breaks"]), int(s.get("skipped") or 0)
    if k:
        return f"skipped {k} of {n} ad breaks"
    return f"recording: {n} ad break{'s' if n != 1 else ''} will be skipped"
