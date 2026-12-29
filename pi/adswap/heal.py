"""self-healing for the player route (opt-in, live.py --heal-s N).

the bug it fixes: overnight youtube tv sometimes replaces the stream with "An error occurred. Please try again
later." with no playing video Browser.frame() returns None, so browser_frames yields nothing, the watchdog has
no video to judge, CoverGuard drops the cover after 60 s, and then nothing ever happens again until someone
restarts it by hand (10-12 h, twice).

the Healer is stepped from browser_frames' on_idle (at least once a second, frames or not) and probes the tab
every couple of seconds:
  - unhealthy = the tab is on a tv.youtube.com/watch url and for heal_s there has been no advancing video (no
    video element, an error page, a stuck readyState, frozen, or paused while control.json user_paused is false).
    a pause the person asked for, an ended recording and any other page (guide, home) are left alone.
  - a url change somebody else made (a person, the phone remote) counts as progress, as it does for the watchdog.
  - when unhealthy: cover down + sound on at once (on_unhealthy), then a ladder: play() if it is only paused,
    reload, reload, then navigate to the last url where video was advancing, forever, waiting base_s, 2*base_s,
    ... up to cap_s between tries. never gives up, never hammers: at the cap it is one page load per 5 minutes.
  - devtools unreachable for gone_s: DevtoolsGone; live.main restores the sound and exits EXIT_DEVTOOLS so systemd
    restarts the whole thing.
with act=False it only watches (health for status.json) and never touches the tab.
"""
import logging
import time

from adswap import player
from adswap.control import DEFAULT_CONTROL

log = logging.getLogger("adswap.heal")

EXIT_DEVTOOLS = 4   # next to guards' 3 (cover.py keeps dying): devtools has been unreachable for gone_s


class DevtoolsGone(Exception):
    """chromium's devtools port has not answered for minutes: restart the process (live.main exits EXIT_DEVTOOLS)."""


def wait_after(n, base_s=15.0, cap_s=300.0):
    """seconds to wait after the n-th heal action (0-based): quick at first, then one try per cap_s."""
    return min(cap_s, base_s * 2 ** n)


class Healer:
    def __init__(self, browser, heal_s=45.0, act=True, control=lambda: DEFAULT_CONTROL, on_unhealthy=None,
                 every=2.0, gone_s=180.0, base_s=15.0, cap_s=300.0, stable_s=120.0, reloads=2,
                 rules=player.ERROR_RULES, clock=time.monotonic):
        self.browser, self.heal_s, self.act, self.control = browser, heal_s, act, control
        self.on_unhealthy, self.every, self.gone_s = on_unhealthy, every, gone_s
        self.base_s, self.cap_s, self.stable_s, self.reloads = base_s, cap_s, stable_s, reloads
        self.rules, self.clock = rules, clock
        self.health, self.detail = "starting", ""
        self.last = {}            # the last STATE_JS answer (url, t, paused, ...), for status.json
        self.healing = False      # unhealthy and acting: callers keep the cover down meanwhile
        self.actions = 0          # heal actions since the video last played for stable_s (sets the backoff)
        self.good_url = None      # last watch url where the video was advancing
        self._polled = self._unreach_since = self._progress_at = self._down_at = None
        self._last_t = self._last_url = self._own_url = self._playing_since = None
        self._acted_at, self._next_at, self._last_action = None, 0.0, None
        self._played = False      # play() already tried in this episode
        self._noted = None        # page we already said we leave alone (log once)

    # ---------- probing ----------

    def step(self):
        """call often (every second is fine); probes the tab at most every `every` s. may raise DevtoolsGone."""
        now = self.clock()
        if self._polled is not None and now - self._polled < self.every:
            return
        self._polled = now
        try:
            s = self.browser.eval(player.STATE_JS) or {}
        except Exception as e:  # chromium restarting, tab gone, socket dropped
            self._unreachable(now, e)
            return
        if self._unreach_since is not None:
            log.info("heal: devtools answers again after %.0fs", now - self._unreach_since)
            self._unreach_since = None
        self._judge(now, s)

    def _unreachable(self, now, e):
        if self._unreach_since is None:
            self._unreach_since = now
            log.warning("heal: devtools unreachable (%s: %s); exiting if it stays so for %.0fs", type(e).__name__, e,
                        self.gone_s)
        down = now - self._unreach_since
        self.health, self.detail = "no_video", f"devtools unreachable for {down:.0f}s"
        if self.act and down >= self.gone_s:
            raise DevtoolsGone(f"devtools unreachable for {down:.0f}s ({type(e).__name__}: {e})")

    def _error_text(self):
        try:
            return player.error_page(self.browser, self.rules)
        except Exception as e:  # the generic rule does not need it
            log.debug("heal: error-page check failed: %s", e)
            return None

    # ---------- judging ----------

    def _progress(self, now):
        self._progress_at = now

    def _judge(self, now, s):
        self.last = s
        url = s.get("url") or ""
        if self._progress_at is None:
            self._progress_at = now
        if url != self._last_url:
            if url == self._own_url:
                self._own_url = None   # our own navigation landed: not someone else's progress
            elif self._last_url is not None:
                log.info("heal: tab url changed to %s (not by us): counts as progress", url[:100])
                self._progress(now)
                self._stop_healing("the url was changed by someone")
            self._last_url, self._last_t = url, None
        t, prev_t = s.get("t"), self._last_t
        advancing = (t is not None and prev_t is not None and abs(t - prev_t) > 0.05
                     and not s.get("paused") and not s.get("ended"))
        self._last_t = t
        if not player.is_watch_url(url):
            self._off_watch(now, url)
            return
        self._noted = None
        if t is not None and prev_t is None and not s.get("paused") and not self.healing:
            return   # first look at this video: one more probe tells whether it advances
        if advancing:
            self._advancing(now, url)
            return
        self._playing_since = None
        if s.get("ended"):  # a finished recording: replaying it from 0:00 is not a fix (same rule as the watchdog)
            self.health, self.detail = "ok", "ended"
            self._progress(now)
            self._stop_healing("the video ended")
            return
        if t is not None and s.get("paused") and self.control().get("user_paused"):
            self.health, self.detail = "ok", "paused by the user"
            self._progress(now)
            self._stop_healing("the user paused")
            return
        if t is None and not self.healing and now - self._progress_at < 4:
            self.health, self.detail = "no_video", "loading"   # a channel change takes a few seconds; no page scan yet
            return
        err = self._error_text()
        if err:
            why, detail = "error_page", f"error page: {err!r}"
        elif t is None:
            why, detail = "no_video", "no video element"
        elif s.get("paused"):
            why, detail = "stalled", f"paused at t={t:.1f}"
        else:
            why, detail = "stalled", f"not advancing at t={t:.1f} (readyState {s.get('rs')})"
        recent = self._acted_at is not None and now - self._acted_at < 20 and self._last_action in ("reload", "navigate")
        self.health, self.detail = ("reloading" if recent else why), detail
        if not self.act or now - self._progress_at < self.heal_s:
            return
        if not self.healing:
            self.healing = True
            self._down_at = self._down_at if self._down_at is not None else self._progress_at
            log.error("heal: no advancing video for %.0fs (%s) at %s: cover down, sound on, healing",
                      now - self._progress_at, detail, url[:100])
            if self.on_unhealthy is not None:
                try:
                    self.on_unhealthy()
                except Exception as e:
                    log.error("heal: taking the cover down failed: %s", e)
        if now >= self._next_at:
            self._heal(now, s, why, url)

    def _off_watch(self, now, url):
        """the guide, the home page, a settings page: a person is browsing, not a failure. leave it alone."""
        self._progress(now)
        self._playing_since = None
        self.health, self.detail = "no_video", "not on a watch page"
        self._stop_healing("the tab left the watch page")
        self._down_at = None
        if self._noted != url:
            if self._noted is None and self.good_url and self.on_unhealthy:
                try:
                    self.on_unhealthy()   # left a channel in the middle of a break: no picture over the menus
                except Exception as e:
                    log.error("heal: taking the cover down failed: %s", e)
            self._noted = url
            log.info("heal: tab is on %s (not a watch page): leaving it alone", url[:100] or "?")

    def _advancing(self, now, url):
        self._progress(now)
        self.health, self.detail = "ok", ""
        self.good_url = url
        if self._playing_since is None:
            self._playing_since = now
        if self._down_at is not None:
            log.info("heal: video advancing again at %s: stream back after %.1f min (%d heal actions)", url[:100],
                     (now - self._down_at) / 60, self.actions)
        self._down_at, self.healing, self._played = None, False, False
        if self.actions and now - self._playing_since >= self.stable_s:
            self.actions, self._next_at = 0, 0.0   # it has played for a while: the next problem starts quick again

    def _stop_healing(self, why):
        if self.healing:
            log.info("heal: stopped healing: %s", why)
        self.healing, self._played = False, False

    # ---------- acting ----------

    def _heal(self, now, s, why, url):
        """one rung of the ladder. the wait before the next one grows with every action, capped at cap_s."""
        if s.get("t") is not None and s.get("paused") and why != "error_page" and not self._played:
            action, target = "play", None
            self._played = True
        elif self.actions < self.reloads or not self.good_url:
            action, target = "reload", None
        else:
            action, target = "navigate", self.good_url
        wait = wait_after(self.actions, self.base_s, self.cap_s)
        # formatted here, not by logging: the log's rate limit keys on the template and would drop every rung < 60 s
        # after the one before (seen on the pi: reload at 0:00 logged, navigate at 0:30 not)
        log.error("heal #%d: %s%s (%s, down %.1f min); next try in %.0fs if it is still down" % (
            self.actions + 1, action, f" to {target[:100]}" if target else "", self.detail,
            (now - self._down_at) / 60, wait))
        try:
            if action == "play":
                self.browser.eval(player.video_js("v.play()"))
            elif action == "reload":
                self.browser.call("Page.reload")
            else:
                self._own_url = target if target != url else None
                self.browser.call("Page.navigate", url=target)
        except Exception as e:  # counts as a try: the backoff still grows, so a dead tab is not hammered
            log.error("heal: %s failed: %s: %s", action, type(e).__name__, e)
        self.actions += 1
        self._acted_at, self._last_action, self._next_at = now, action, now + wait


class GatedWatchdog:
    """the watchdog sits out while the healer is healing, so the two never reload the same tab at once."""

    def __init__(self, dog, healer):
        self.dog, self.healer = dog, healer

    def step(self, *a, **kw):
        if self.healer.healing:
            return []
        return self.dog.step(*a, **kw)


def cover_down(actuator, cover=None, now=None):
    """the stream is gone: overlay down and sound on now, even if we already think it is down (a reload gives a
    fresh <video>, and the os mute may be stale). never raises."""
    now = time.monotonic() if now is None else now
    try:
        from adswap.state import BREAK, GAME
        if actuator.tv_shows == BREAK:
            res = actuator.apply(GAME, now)
            log.error("heal: cover %s", "DOWN" if res and res[1] else "down FAILED (retried every second)")
        elif cover is not None:
            cover.to_tv()
    except Exception as e:
        log.error("heal: cover down failed: %s", e)
