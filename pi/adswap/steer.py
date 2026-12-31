"""what the tv shows, given the detector, the phone remote and the healer; plus the status heartbeat.

  decide()    pure: (detector state, control.json, now, healing) -> (GAME | BREAK, why). the one place the rule lives
  Steering    per tick: reads control.json about once a second and turns the detector's state into what to show;
              between ticks (idle) it only ever takes the cover DOWN, never up
  Heartbeat   writes status.json about once a second (control.write_status), frames or not; a failed write is logged
              (rate-limited) and never reaches the loop
  Hooks       wires the above (and heal.Healer) into live.main from --heal-s / --state-dir. both off = nothing is
              wrapped and run() gets no steer: exactly the old behaviour

the cover-down safety paths (CoverGuard, failing ticks, stale feed, CoverFatal) never go through decide(): they call
the actuator directly, and decide() is only asked on a good tick, so they always win over an override. the healer
does go through it (healing -> GAME, first in the list).
"""
import logging
import time

from adswap import control as ctl
from adswap.guards import RateLimiter
from adswap.state import BREAK, GAME
from adswap.tally import Tally

log = logging.getLogger("adswap.steer")


def decide(state, control=None, now=0.0, healing=False, pinned=False):
    """what to show: (GAME | BREAK, why). control = a read_control() dict or None (no --state-dir). pinned = a
    --skip-maps seek is landing: cover, unless healing / off / an override says otherwise."""
    if healing:
        return GAME, "healing"
    if control is None:
        return (BREAK, "skip") if pinned else (state, "detector")
    if control.get("enabled") is False:
        return GAME, "off"
    o = control.get("override")
    if isinstance(o, dict) and o.get("show") in ("tv", "cover") and (o.get("until") or 0) > now:
        return (BREAK if o["show"] == "cover" else GAME), f"override {o['show']}"
    if pinned:
        return BREAK, "skip"
    return state, "detector"


class Steering:
    """the per-tick hook run() calls (steer=...): Tick in, the state to hand the actuator out."""

    def __init__(self, actuator, state_dir=None, healer=None, every=1.0, clock=time.monotonic, wall=time.time,
                 read=ctl.read_control):
        self.actuator, self.dir, self.healer = actuator, state_dir, healer
        self.every, self.clock, self.wall, self.read = every, clock, wall, read
        self.control = None if state_dir is None else dict(ctl.DEFAULT_CONTROL)
        self.tick = None           # the last Tick (p_ad, state) for status.json
        self.tick_at = None
        self._read_at = None
        self._why = "detector"
        self._err = RateLimiter(60.0, clock)
        self.pin = None            # --skip-maps: callable, True while a skip holds the cover (skip.SkipPlayback.holding)
        self.mapped = None         # --skip-maps: callable, True while the tab plays a recording with a skip map: the map
                                   # owns the ads then, the detector (trained on sports) would cover the show itself
        self.show = None           # --show-head: callable(state) -> state; in show mode the clip show head's verdict
                                   # replaces the sports detector's (showhead.ShowMode.decide)

    def refresh(self):
        """re-read control.json if a second has passed. read_control never raises; this guards it anyway."""
        if self.dir is None:
            return self.control
        now = self.clock()
        if self._read_at is None or now - self._read_at >= self.every:
            self._read_at = now
            try:
                self.control = self.read(self.dir, now=self.wall())
            except Exception as e:  # keep the last good one
                if self._err.allow("read") is not None:
                    log.error("control.json read failed: %s", e)
        return self.control

    def user_paused(self):
        c = self.refresh()
        return bool(c and c.get("user_paused"))

    def _decide(self, state):
        if self.mapped is not None and self.mapped():
            state = GAME
        elif self.show is not None:
            state = self.show(state)
        healing = bool(self.healer is not None and self.healer.act and self.healer.healing)
        show, why = decide(state, self.refresh(), self.wall(), healing, bool(self.pin is not None and self.pin()))
        if why == "skip":   # logged by skip.py; flipping self._why would log "back to the detector" after every skip
            return show, why
        if why != self._why:
            self._log_change(why, state)
            self._why = why
        return show, why

    def _log_change(self, why, state):
        o = (self.control or {}).get("override") or {}
        until = time.strftime("%H:%M:%S", time.localtime(o["until"])) if o.get("until") else "?"
        text = {"healing": "healer is working on the stream: no cover",
                "off": "control: adswap OFF: tv shown, sound on; the detector keeps scoring and logging",
                "override tv": f"control: override: show the tv until {until}",
                "override cover": f"control: override: cover until {until}",
                "detector": f"control: back to the detector (it says {state})"}[why]
        log.info("%s", text)

    def __call__(self, k):
        self.tick, self.tick_at = k, self.clock()
        show, why = self._decide(k.state)
        if k.changed and show != k.state:
            log.info("t=%8.2f %s: would %s, not doing it", k.t, why,
                     "cover (BREAK)" if k.state == BREAK else "uncover (GAME)")
        return show

    def would_cover(self):
        """may a cover go up now (not healing, not switched off, no "show the tv" override)? no logging."""
        healing = bool(self.healer is not None and self.healer.act and self.healer.healing)
        return decide(BREAK, self.refresh(), self.wall(), healing)[0] == BREAK

    def idle(self, state, now=None):
        """between ticks: if control / the healer say no cover and it is up, take it down. never puts it up (no
        fresh frame = nothing to judge; the next good tick does that). now = the loop's time (see Hooks.now)."""
        show, _ = self._decide(state)
        if show == GAME and self.actuator.tv_shows == BREAK:
            res = self.actuator.apply(GAME, self.clock() if now is None else now)
            if res:
                log.info("control: cover %s", "DOWN" if res[1] else "down FAILED (retrying)")


class Heartbeat:
    """status.json about once a second. fields() builds the dict; any failure (fields or write) is logged at most
    once a minute and swallowed: the remote losing its status must never cost the loop a tick."""

    def __init__(self, state_dir, fields, every=1.0, clock=time.monotonic, write=ctl.write_status):
        self.dir, self.fields, self.every, self.clock, self.write = state_dir, fields, every, clock, write
        self._at = None
        self._err = RateLimiter(60.0, clock)
        self.failures = 0

    def beat(self):
        now = self.clock()
        if self._at is not None and now - self._at < self.every:
            return False
        self._at = now
        try:
            self.write(self.dir, **self.fields())
            return True
        except Exception as e:
            self.failures += 1
            n = self._err.allow("write")
            if n is not None:
                log.error("status.json write failed (%s: %s)%s", type(e).__name__, e, f"; {n} more since" if n else "")
            return False


def status_fields(pipeline, actuator, steering, healer=None, clock=time.monotonic, fresh_s=10.0):
    """the fields control.py documents, plus a few extras (detail, heal_actions, would_show) readers may ignore."""
    k, c = steering.tick, steering.control or ctl.DEFAULT_CONTROL
    if healer is not None:
        health, detail = healer.health, healer.detail
        tab = healer.last or {}
    else:
        fresh = steering.tick_at is not None and clock() - steering.tick_at < fresh_s
        health, detail, tab = ("starting" if k is None else "ok" if fresh else "no_video"), "", {}
    show, why = decide(pipeline.state, steering.control, steering.wall(),
                       bool(healer is not None and healer.act and healer.healing))
    return {"health": health, "detail": detail, "state": pipeline.state,
            "p_ad": None if k is None else round(float(k.p_ad), 4), "covered": actuator.tv_shows == BREAK,
            "enabled": c.get("enabled", True), "override": c.get("override"),
            "url": tab.get("url"), "video_t": tab.get("t"), "paused": tab.get("paused"),
            "why": why, "heal_actions": getattr(healer, "actions", 0), **_insight(pipeline, k)}


def _insight(pipeline, k):
    """train mode extras: this frame's own class mix (before the filter) and the detector's thresholds."""
    out = {}
    try:
        if k is not None and getattr(k, "probs", None) is not None and len(k.probs) == 3:
            out["p_frame"] = [round(float(x), 3) for x in k.probs]   # GAME, STUDIO, AD
        det = getattr(pipeline, "detector", None)
        if det is not None and hasattr(det, "enter"):
            out["enter"], out["leave"] = float(det.enter), float(det.leave)
    except Exception:
        pass
    return out


def chain(first, *hooks):
    """first(*args) as before (it may raise: CoverGuard today), then each hook() with no args. a hook's error is
    logged (rate-limited) and dropped, except the ones that are meant to end the run."""
    from adswap.guards import CoverFatal
    from adswap.heal import DevtoolsGone
    lim = RateLimiter(60.0)

    def run(*args):
        if first is not None:
            first(*args)
        for h in hooks:
            try:
                h()
            except (DevtoolsGone, CoverFatal):
                raise
            except Exception as e:
                if lim.allow(getattr(h, "__name__", "hook")) is not None:
                    log.error("idle hook %s failed: %s: %s", getattr(h, "__name__", "?"), type(e).__name__, e)
    return run


class Hooks:
    """everything --heal-s / --state-dir add to live.main. both off: watchdog(), on_idle(), on_tick() hand back
    what they were given and run_kwargs() is empty, so the loop is exactly what it was."""

    def __init__(self, heal_s, state_dir, pipeline, actuator, cover=None, browser=None, clock=time.monotonic,
                 wall=time.time):
        from adswap import heal
        self.on = bool(heal_s) or state_dir is not None
        self.healer = self.steering = self.heartbeat = self.tally = None
        self.t = None   # the loop's time, as on_idle / on_tick last gave it (see now())
        self.extra_status = None   # --skip-maps: callable -> more status.json fields
        if not self.on:
            return
        self.dir = ctl.state_dir(state_dir) if state_dir is not None else None
        self.pipeline, self.actuator, self.clock, self.browser = pipeline, actuator, clock, browser
        self.steering = Steering(actuator, self.dir, clock=clock, wall=wall)
        if browser is not None:  # player route: watch the tab (and heal it if asked)
            self.healer = heal.Healer(browser, heal_s=heal_s or 45.0, act=bool(heal_s),
                                      control=lambda: self.steering.refresh() or ctl.DEFAULT_CONTROL,
                                      on_unhealthy=lambda: heal.cover_down(actuator, cover, self.now()), clock=clock)
            self.steering.healer = self.healer
        elif heal_s:
            log.warning("--heal-s only works with --player; ignored")
        if self.dir is not None:
            self.heartbeat = Heartbeat(self.dir, self._status, clock=clock)
            self.tally = Tally(self.dir, self._hiding, clock=clock, wall=wall)
        log.info("hooks: heal=%s state-dir=%s", f"{heal_s:g}s" if heal_s and self.healer else "off",
                 self.dir if self.dir is not None else "off")

    def _status(self):
        f = status_fields(self.pipeline, self.actuator, self.steering, self.healer, self.clock)
        if getattr(self.browser, "hidden", False):     # adswap/display.py: the video plays, but nobody can see it
            f.update(health="hidden", detail="the browser's window is minimized: the tv shows the desktop")
        try:   # nerd mode's extra numbers: a page nobody needs must never cost the remote its status
            from adswap import nerd
            f.update(nerd.brain(self.pipeline, self.browser))
        except Exception:
            pass
        return {**f, **self.extra_status()} if self.extra_status is not None else f

    def _hooks(self):
        hs = []
        if self.healer is not None:
            hs.append(self.healer.step)
        if self.steering is not None:
            hs.append(self.steer_idle)
        if self.heartbeat is not None:
            hs.append(self.heartbeat.beat)
        if self.tally is not None:
            hs.append(self.tally.step)
        return hs

    def _hiding(self):
        """ads are being hidden right now: the cover is up and the tab is not known to be paused under it."""
        tab = (self.healer.last if self.healer is not None else None) or {}
        return self.actuator.tv_shows == BREAK and not tab.get("paused")

    def now(self):
        """the time to hand the actuator: the loop's own (seconds since it started), which is what run() and
        CoverGuard use. the actuator spaces its retries by it, and a failed cover-down stamped with the monotonic
        clock (hours ahead of the loop's time) would block every later retry: a cover stuck up."""
        return self.t if self.t is not None else self.clock()

    def _timed(self, f):
        def run(*args):
            if args:
                self.t = args[0]
            f(*args)
        return run

    def steer_idle(self):
        self.steering.idle(self.pipeline.state, self.now())

    def watchdog(self, dog):
        from adswap import heal
        return heal.GatedWatchdog(dog, self.healer) if self.healer is not None and self.healer.act else dog

    def on_idle(self, first):
        """browser_frames' on_idle: CoverGuard first (as today), then healer, control, status."""
        return self._timed(chain(first, *self._hooks())) if self.on else first

    def on_tick(self, first):
        """camera / file routes have no on_idle: run control + status once per frame instead."""
        if not self.on:
            return first
        return self._timed(chain(first, *self._hooks()))

    def run_kwargs(self):
        return {"steer": self.steering} if self.steering is not None else {}
