"""how much advertising the cover has hidden: one short line on the cover, and `skipper count`. all local: the numbers
live in one small file in the state folder and are never sent anywhere.

  tally.json   written by live.py (Tally, from steer.Hooks): {"day", "day_s", "total_s", "since"}
  tally.off    exists = no line on the cover (`skipper count off`); the counting goes on

what is measured is time: seconds the cover was up while the tab was playing. skipper sees that ads are on, not where
one ends and the next begins, so the number of ads is an estimate (AD_S each); the README says so.
it is not "time saved": a live break lasts as long either way.
"""
import logging
import time
from pathlib import Path

from adswap import control as ctl

log = logging.getLogger("adswap.tally")
AD_S = 30.0          # the usual tv spot. many are 15 s, so this leans low
DAY_STARTS_H = 5     # a late game still belongs to the evening it started on
MAX_GAP_S = 5.0      # a longer gap between two looks (stall, restart) is not counted
SAVE_S = 60.0        # while covered; also saved each time the cover comes down


def path(d):
    return Path(d) / "tally.json"


def day_of(now):
    return time.strftime("%Y-%m-%d", time.localtime(now - DAY_STARTS_H * 3600))


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12 else 0.0


def read(d, now=None):
    """always a full dict; a missing or broken file reads as nothing counted yet. day_s is 0 once the day is over."""
    now = time.time() if now is None else now
    raw = ctl.read_json(path(d)) or {}
    day = day_of(now)
    since = raw.get("since")
    return {"day": day, "day_s": _num(raw.get("day_s")) if raw.get("day") == day else 0.0,
            "total_s": _num(raw.get("total_s")), "since": since if isinstance(since, str) else day}


def ads(seconds):
    return int(seconds // AD_S)


def line(d, now=None):
    """the line on the cover, "14 ads skipped tonight · 312 in total", or None: switched off, or too little counted yet to say anything."""
    now = time.time() if now is None else now
    if (Path(d) / "tally.off").exists():
        return None
    r = read(d, now)
    n, total = ads(r["day_s"]), ads(r["total_s"])
    if total < 2:
        return None
    if n < 2:   # the first break of the day
        return f"{total:,} ads skipped in total"
    h = time.localtime(now).tm_hour
    text = f"{n:,} ads skipped {'tonight' if h >= 17 or h < DAY_STARTS_H else 'today'}"
    return f"{text} · {total:,} in total" if total > n else text   # the first day: one number says it


class Tally:
    """step() about once a second with whether hidden ads are playing right now."""

    def __init__(self, d, hiding, clock=time.monotonic, wall=time.time):
        self.dir, self.hiding, self.clock, self.wall = d, hiding, clock, wall
        self.n = read(d, wall())
        self._last = self._saved = None   # when we last looked and were hiding / when we last saved
        from adswap.guards import RateLimiter   # here, not on top: it loads numpy, which cover.py must not wait for
        self._err = RateLimiter(60.0, clock)

    def step(self):
        now, on = self.clock(), bool(self.hiding())
        if self._last is not None and 0 < now - self._last <= MAX_GAP_S:
            day, dt = day_of(self.wall()), now - self._last
            if day != self.n["day"]:
                self.n["day"], self.n["day_s"] = day, 0.0
            self.n["day_s"] += dt
            self.n["total_s"] += dt
        was, self._last = self._last, now if on else None
        if on and was is None:
            self._saved = now
        elif was is not None and (not on or now - self._saved >= SAVE_S):
            self._saved = now
            self.save()

    def save(self):
        try:
            ctl.write_json(path(self.dir), {k: round(v, 1) if isinstance(v, float) else v for k, v in self.n.items()})
        except Exception as e:   # a full disk must not cost the loop anything
            if self._err.allow("write") is not None:
                log.error("tally.json write failed: %s", e)


def main(argv):
    d = ctl.state_dir()
    cmd = argv[0] if argv else ""
    if cmd in ("on", "off"):
        off = d / "tally.off"
        off.touch() if cmd == "off" else off.unlink(missing_ok=True)
        print(f"the ad count on the cover is {cmd}")
    elif cmd:
        raise SystemExit("usage: skipper count [on|off]")
    else:
        n = read(d)
        for name, s in (("today", n["day_s"]), (f"since {n['since']}", n["total_s"])):
            print(f"{name}: {ads(s):,} ads skipped, {s / 60:,.0f} min")


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
