""""pi as player" mode: the pi plays youtube tv itself in chromium, so there is no capture card and no cec.

  chromium (tv.youtube.com, --remote-debugging-port=9222) --devtools--> Browser.frame(): a picture of the
  <video> element only (the tab's own surface, so the cover on top never gets in) -> live.py's detector
  -> BREAK: cover.py overlay up + tab muted;  GAME: overlay down + unmuted.

tested on the pi 5 (2026-10-30): widevine-protected 1080p plays in chromium 155, the devtools grab returns
real pixels, and keeps returning fresh frames while the overlay covers the screen.

chromium must be started from the desktop session's environment; over ssh it hangs on every page load
unless DBUS_SESSION_BUS_ADDRESS is set (and --password-store=basic avoids a keyring prompt). see
start_chromium() and pi/README.md.
"""
import base64
import itertools
import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.request

import numpy as np

log = logging.getLogger("adswap.player")

PORT = 9222
URL = "https://tv.youtube.com"

# the largest playing <video>, as a css-pixel rect and the page's size to scale it by
_VIDEO_RECT_JS = """(() => {
  let best = null, area = 0;
  for (const v of document.querySelectorAll('video')) {
    const r = v.getBoundingClientRect(), a = r.width * r.height;
    if (a > area && v.readyState >= 2) { best = r; area = a; }
  }
  return best && {x: best.x, y: best.y, w: best.width, h: best.height, vw: innerWidth, vh: innerHeight,
                  url: location.href};
})()"""


# the biggest <video>'s state (what the watchdog and collect.py look at)
STATE_JS = """(() => { const v = [...document.querySelectorAll('video')].sort((a, b) =>
  b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0];
  return v ? {t: v.currentTime, d: v.duration, paused: v.paused, ended: v.ended, rs: v.readyState, muted: v.muted,
              rate: v.playbackRate, url: location.href}
           : {url: location.href}; })()"""


def video_js(body):
    """run `body` with `v` = the biggest <video>; returns false if there is none."""
    return f"""(() => {{ const v = [...document.querySelectorAll('video')].sort((a, b) =>
      b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0]; if (!v) return false; {body}; return true; }})()"""


def seek(browser, t):
    """set the biggest <video>'s currentTime (youtube tv ignores js clicks on its own skip buttons; the page holds ~30
    dead <video>s, hence the biggest). True if there was a video."""
    return bool(browser.eval(video_js(f"v.currentTime = {float(t):.3f}")))


# the "are you still watching" prompt. data, not code: a prompt is a visible container whose text matches
# one of `prompt_text`; we click a button inside it only if its whole label (lowercased, punctuation
# squashed) is in `allow`. anything else (no, cancel, settings, ...) is never touched.
PROMPT_RULES = {
    "containers": ['dialog', '[role="dialog"]', '[role="alertdialog"]', '[aria-modal="true"]',
                   'tp-yt-paper-dialog', 'yt-confirm-dialog-renderer',
                   '[class*="dialog" i]', '[class*="modal" i]', '[class*="popup" i]', '[class*="overlay" i]'],
    "prompt_text": ["still watching", "are you (still )?there", "continue watching", "inactiv"],
    "buttons": ['button', '[role="button"]', 'tp-yt-paper-button', 'yt-button-renderer', 'a'],
    "allow": ["yes", "continue watching", "i'm still watching", "yes i'm still watching"],
}

# returns null (nothing there), {seen} (a prompt, but no allowed button) or {seen, clicked}.
# `dry` = report what would be clicked without clicking.
_PROMPT_JS = r"""((rules, dry) => {
  const norm = s => (s || '').toLowerCase().replace(/[\u2018\u2019`]/g, "'").replace(/[^a-z' ]+/g, ' ')
                             .replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(), c = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && c.visibility !== 'hidden' && c.display !== 'none'; };
  const res = rules.prompt_text.map(s => new RegExp(s, 'i'));
  for (const box of document.querySelectorAll(rules.containers.join(','))) {
    if (!shown(box)) continue;
    const text = box.innerText || '';
    if (!res.some(re => re.test(text))) continue;
    const seen = text.replace(/\s+/g, ' ').trim().slice(0, 160);
    for (const b of box.querySelectorAll(rules.buttons.join(','))) {
      const label = norm(b.innerText || b.getAttribute('aria-label'));
      if (shown(b) && rules.allow.includes(label)) { if (!dry) b.click(); return {seen, clicked: label}; }
    }
    return {seen};
  }
  return null;
})(%s, %s)"""


def dismiss_prompt(browser, rules=PROMPT_RULES, dry=False):
    """click the allowed button of an "are you still watching" prompt if one is up. returns the label
    clicked (or would-be clicked in dry mode), else None. logs what it saw and clicked."""
    r = browser.eval(_PROMPT_JS % (json.dumps(rules), "true" if dry else "false"))
    if not r:
        return None
    if r.get("clicked"):
        log.info("prompt %r: %s %r", r.get("seen", "")[:80], "would click" if dry else "clicked", r["clicked"])
        return r["clicked"]
    log.warning("prompt %r is up but has no allowed button (allow=%s)", r.get("seen", "")[:80], rules["allow"])
    return None


# the "recording is over" screen: when a recording ends (or a channel window runs out) youtube tv shows its own
# end/next screen ("JUST WATCHED", "MORE TO WATCH", ...) instead of ending the <video>. data, not code, and
# read-only: this rule never clicks anything. a hit is a *visible* element whose own short text matches one of
# `text` (case-insensitive, whitespace squashed); big containers that merely contain such words are ignored via
# `max_len`. the caller requires the hit to persist for `persist_s` with playback not advancing (see `pos` below).
END_RULES = {
    "text": [r"^just watched$", r"^more to watch$", r"^watch again$"],  # not "up next": the up-next tile is always in the player chrome
    "max_len": 40,
    "skip": "ytu-up-next, ytu-time-bar, ytu-player-controller, [class*=controls]",  # always-rendered player chrome
    "persist_s": 60.0,
}

# returns {label, pos}: the matched label (the element's text, lowercased) or null, and the playback position
# (the biggest <video>'s currentTime, else the `ytu-time-bar .current-time` text) or null
_END_JS = r"""((rules) => {
  const shown = e => { const r = e.getBoundingClientRect(), c = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0
                              && r.top < innerHeight && r.left < innerWidth
                              && c.visibility !== 'hidden' && c.display !== 'none' && parseFloat(c.opacity) > 0.05; };
  const res = rules.text.map(s => new RegExp(s, 'i'));
  let pos = null, best = 0;
  for (const v of document.querySelectorAll('video')) {
    const r = v.getBoundingClientRect(); if (r.width * r.height >= best) { best = r.width * r.height; pos = v.currentTime; } }
  if (pos === null) { const t = document.querySelector('ytu-time-bar .current-time'); if (t) pos = t.innerText.trim(); }
  for (const e of document.body ? document.body.querySelectorAll('*') : []) {
    if (e.tagName === 'VIDEO' || e.tagName === 'SCRIPT' || e.tagName === 'STYLE') continue;
    const text = (e.innerText || '').replace(/\s+/g, ' ').trim();
    if (!text || text.length > rules.max_len) continue;
    if (rules.skip && e.closest(rules.skip)) continue;
    if (res.some(re => re.test(text)) && shown(e)) return {label: text.toLowerCase(), pos};
  }
  return {label: null, pos};
})(%s)"""


def end_screen_state(browser, rules=END_RULES):
    """(label, pos): the visible end/next-screen label (see END_RULES) or None, and the playback position."""
    r = browser.eval(_END_JS % json.dumps(rules)) or {}
    return r.get("label") or None, r.get("pos")


def end_screen(browser, rules=END_RULES):
    """the label of a visible end/next-screen element (see END_RULES), else None. only reads the page."""
    return end_screen_state(browser, rules)[0]


class EndScreenDetector:
    """end of a recording: `end_screen()` text seen continuously for `persist_s` seconds while playback is not
    advancing. check() polls the page at most every `every` s; a poll without a hit (or a devtools error), or
    playback moving, starts the count over."""

    def __init__(self, browser, rules=END_RULES, every=2.0, clock=time.monotonic):
        self.browser, self.rules, self.every, self.clock = browser, rules, every, clock
        self.since = self.polled = self.label = self.pos = None

    @staticmethod
    def _moved(a, b):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return abs(a - b) > 0.25
        return a != b

    def check(self):
        """returns (label, seconds it has been up) once it has persisted, else None."""
        now = self.clock()
        if self.polled is not None and now - self.polled < self.every:
            return self._result(now)
        self.polled = now
        try:
            label, pos = end_screen_state(self.browser, self.rules)
        except Exception as e:  # reconnecting etc.: not evidence of anything
            log.debug("end-screen check failed: %s", e)
            label, pos = None, None
        if not label:
            self.since = self.label = None
            return None
        if self.since is None:
            log.info("end/next screen text %r is up; stop if it stays %.0fs with playback frozen", label, self.rules["persist_s"])
        elif self._moved(self.pos, pos):
            log.debug("end/next screen text %r but playback is advancing (%s -> %s)", label, self.pos, pos)
        else:
            self.label = label
            return self._result(now)
        self.since, self.label, self.pos = now, label, pos  # (re)start the count
        return None

    def _result(self, now):
        if self.since is not None and now - self.since >= self.rules["persist_s"]:
            return self.label, now - self.since
        return None


# the "stream died" page: overnight youtube tv sometimes swaps the player for a page saying "An error occurred.
# Please try again later." data, not code, and read-only. the healer (heal.py) only uses a hit to name the problem
# and to skip play() (there is no video to press play on); it heals on "no advancing video" alone, so a reworded
# error page still gets healed, just labelled "no_video" / "stalled" instead of "error_page".
ERROR_RULES = {
    "text": [r"an error occurred", r"please try again later", r"something went wrong", r"playback error",
             r"video (is )?unavailable", r"can.t play this"],
}

# returns the matched snippet of the page's visible text (innerText skips display:none), or null
_ERROR_JS = r"""((rules) => {
  const text = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ');
  for (const s of rules.text) { const m = text.match(new RegExp(s, 'i')); if (m) return m[0].toLowerCase(); }
  return null;
})(%s)"""


def error_page(browser, rules=ERROR_RULES):
    """the matched error text if the tab shows youtube tv's error page (see ERROR_RULES), else None. only reads."""
    return browser.eval(_ERROR_JS % json.dumps(rules)) or None


WATCH_PREFIX = "https://tv.youtube.com/watch"


def is_watch_url(url):
    """a youtube tv player page (as opposed to the guide, home, library, ...)."""
    return isinstance(url, str) and url.startswith(WATCH_PREFIX)


def session_env():
    """the desktop session's environment, so chromium / the overlay can be started from ssh or systemd."""
    uid = os.getuid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def sink_mute(on: bool, run=subprocess.run):
    """mute / unmute the pi's audio output (pipewire default sink). unlike the tab's mute, youtube tv cannot undo
    it: it hands every new ad an unmuted <video>, which leaked ~1-3 s of ad audio per ad until the watchdog caught it."""
    run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if on else "0"], env=session_env(), timeout=3, check=True)


# bubbles chromium would put on the tv and that only a mouse can close. a box may have no mouse, and the phone's
# picture of the tv doesn't even show them. (location is left alone: youtube tv has its own use for it.)
QUIET_PREFS = {
    "credentials_enable_service": False,                                    # "Save password?"
    "credentials_enable_autosignin": False,
    "profile": {"password_manager_enabled": False,
                "password_manager_leak_detection": False,                   # "Change your password"
                "default_content_setting_values": {"notifications": 2}},    # "wants to show notifications"
    "autofill": {"profile_enabled": False, "credit_card_enabled": False},   # "Save address?" / "Save card?"
    "translate": {"enabled": False},                                        # "Translate this page?"
    "signin": {"allowed_on_next_startup": False},                           # "Sign in to Chromium?"
}


def _merge(into, new):
    for k, v in new.items():
        if isinstance(v, dict):
            if not isinstance(into.get(k), dict):
                into[k] = {}
            _merge(into[k], v)
        else:
            into[k] = v
    return into


WIDEVINE = "/opt/WidevineCdm"


def quiet_profile(profile):
    """write QUIET_PREFS into the profile's settings, keeping everything else in there (the youtube tv login is in
    other files). only before chromium starts: it writes its own copy over the file while it runs. never raises."""
    path = os.path.join(os.path.expanduser(profile), "Default", "Preferences")
    try:
        try:
            with open(path, encoding="utf-8") as f:
                prefs = json.load(f)
        except FileNotFoundError:
            prefs = {}
        if not isinstance(prefs, dict):
            raise ValueError("not a settings file")
        old = json.dumps(prefs, sort_keys=True)
        _merge(prefs, QUIET_PREFS)
        if json.dumps(prefs, sort_keys=True) == old:
            return True
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path + ".skipper", "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(prefs, f)
        os.replace(path + ".skipper", path)
        return True
    except (OSError, ValueError) as e:
        log.warning("chromium's settings are left as they are: %s", e)
        return False


def find_widevine(profile, cdm=WIDEVINE):
    """without this nothing plays until chromium's second start ("This video format is not supported"). raspberry pi
    os keeps the copy protection module youtube tv needs in /opt/WidevineCdm, but its chromium 156 doesn't look there:
    it downloads its own, and can only load that at its next start. it reads where to look from a pointer in its
    profile, so write one for the first start. only before chromium starts. a pointer that still leads somewhere is left
    alone. never raises. True if chromium has one to follow."""
    if not os.path.isfile(os.path.join(cdm, "manifest.json")):
        log.warning("no copy protection module in %s: youtube tv may not play (sudo apt install libwidevinecdm0)", cdm)
        return False
    path = os.path.join(os.path.expanduser(profile), "WidevineCdm", "latest-component-updated-widevine-cdm")
    try:
        try:
            with open(path, encoding="utf-8") as f:
                if os.path.isfile(os.path.join(json.load(f)["Path"], "manifest.json")):
                    return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path + ".skipper", "w", encoding="utf-8") as f:
            json.dump({"Path": cdm}, f)
        os.replace(path + ".skipper", path)
        return True
    except OSError as e:
        log.warning("could not point chromium at %s: %s", cdm, e)
        return False


def start_chromium(url=URL, profile="~/.config/adswap-chromium", port=PORT):
    """chromium full screen on the tv, with the devtools port (localhost only). the profile keeps the
    youtube tv login: sign in once by hand in this profile."""
    quiet_profile(profile)
    find_widevine(profile)
    args = ["chromium", "--ozone-platform=wayland", "--password-store=basic", "--no-first-run", "--start-fullscreen", "--hide-crash-restore-bubble",
            # google's sign-in page looks for cameras, and chromium asks the desktop, which puts "Allow app to Use the
            # Camera?" on the tv: no phone tap can reach that window. without this it looks for them itself, silently.
            "--disable-features=WebRtcPipeWireCamera",
            "--autoplay-policy=no-user-gesture-required", f"--remote-debugging-port={port}",
            f"--user-data-dir={os.path.expanduser(profile)}", url]
    return subprocess.Popen(args, env=session_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_chromium(**kw):
    """start_chromium, then stay in the foreground until it exits (for a systemd unit). SIGTERM is passed on."""
    proc = start_chromium(**kw)
    signal.signal(signal.SIGTERM, lambda *_: proc.terminate())
    return proc.wait()


SCRATCH_MARK = "#adswap-scratch"   # the phone remote's hidden guide tab: never the tv


def pick_tab(pages, match="youtube.com"):
    """the tab that is the tv: a matching page on a watch url if there is one, else the first matching page, else
    the first page. the remote's scratch tab is never picked (it also matches "youtube.com", and attaching to it
    after a reconnect would cover and capture a hidden guide page while the tv plays on unwatched)."""
    pages = [t for t in pages if SCRATCH_MARK not in t.get("url", "")]
    if not pages:
        raise ConnectionError("no page tab in chromium")
    hits = [t for t in pages if match in t.get("url", "")]
    return next((t for t in hits if is_watch_url(t.get("url"))), (hits or pages)[0])


def cut(img, rect):
    """the part of a picture of the whole page where the video is. None if (almost) none of it is on screen."""
    h, w = img.shape[:2]
    sx, sy = w / rect["vw"], h / rect["vh"]
    x0, y0 = max(0, round(rect["x"] * sx)), max(0, round(rect["y"] * sy))
    x1, y1 = min(w, round((rect["x"] + rect["w"]) * sx)), min(h, round((rect["y"] + rect["h"]) * sy))
    return img[y0:y1, x0:x1] if x1 - x0 >= 32 and y1 - y0 >= 32 else None


def devtools_socket(url, timeout):
    """a websocket to chromium. skip_utf8_validation: websocket-client otherwise walks every byte of every message in
    plain python, and a picture of the page is half a million of them (most of live.py's cpu). nothing is lost: the
    text is still decoded, so bytes that are not utf-8 still raise."""
    import websocket
    return websocket.create_connection(url, timeout=timeout, suppress_origin=True, skip_utf8_validation=True)


class Browser:
    """minimal chromium devtools client for one tab (needs `websocket-client`)."""

    def __init__(self, port=PORT, match="youtube.com", timeout=15.0):
        self.port, self.match, self.timeout = port, match, timeout
        self._ws = None
        self._ids = itertools.count(1)

    def _connect(self):
        tabs = json.load(urllib.request.urlopen(f"http://localhost:{self.port}/json/list", timeout=5))
        tab = pick_tab([t for t in tabs if t.get("type") == "page"], self.match)
        self._ws = devtools_socket(tab["webSocketDebuggerUrl"], self.timeout)
        log.info("devtools: attached to %s", tab.get("url", "?")[:80])

    def call(self, method, **params):
        if self._ws is None:
            self._connect()
        i = next(self._ids)
        try:
            self._ws.send(json.dumps({"id": i, "method": method, "params": params}))
            while True:
                msg = json.loads(self._ws.recv())
                if msg.get("id") == i:
                    break
        except Exception:
            self.close()
            raise
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    def eval(self, js):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True)
        return r.get("result", {}).get("value")

    def close(self):
        if self._ws is not None:
            try:
                self._ws.close()
            finally:
                self._ws = None

    def frame(self, width=640):
        """BGR picture of the video element (None if no video is playing), scaled to ~`width` px wide."""
        rect = self.eval(_VIDEO_RECT_JS)
        if not rect or rect["w"] < 32 or rect["h"] < 32:
            return None
        if not is_watch_url(rect["url"]):   # the previews on the home and welcome pages are nobody's game
            return None
        img = self._light_frame(rect, width) if self.light_capture else None
        if img is None:
            img = self._full_frame(rect, width)
        if img is not None and getattr(self, "peek", None):
            write_peek(self.peek, img)
        return img

    def _full_frame(self, rect, width):
        import cv2
        # always the whole page, cut to the video here: with a clip smaller than the page chromium redraws the page at
        # that size, and the tv flashes white at every picture (measured on a pi 5, 2026-12-29)
        r = self.call("Page.captureScreenshot", format="jpeg", quality=int(getattr(self, "capture_quality", 95)), captureBeyondViewport=False)
        img = cv2.imdecode(np.frombuffer(base64.b64decode(r["data"]), np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            img = cut(img, rect)
        if img is not None and img.shape[1] > width:  # scaled here: chromium's own rescale flickered the tv white
            img = cv2.resize(img, (width, round(img.shape[0] * width / img.shape[1])), interpolation=cv2.INTER_AREA)
        return img

    light_capture = False      # live.py --light-capture: small pictures from the compositor while the game is showing
    covered = staticmethod(lambda: False)   # live.py: is our cover up right now
    LIGHT_WAIT_S = 0.5         # a picture normally takes a few hundredths of a second
    LIGHT_REST_S = 60.0        # after a failure: full-size pictures for this long
    LIGHT_AFTER_COVER_S = 3.0  # chromium needs a moment to draw at full speed again
    _light_rest_until = 0.0

    def _light_frame(self, rect, width):
        """the page as chromium's compositor scales it down itself, so nobody reads back and encodes 1920x1080 every
        second (that costs a 60 fps game some of its frames). None = take the full-size picture instead:
          - under our cover: chromium hardly draws there, so a small picture can come up to a second late, and the
            game would come back late. the full-size one makes chromium draw, and there is no game to disturb.
          - the video is not as wide as the page (it would be cut from too small a picture), or no picture came."""
        import cv2
        now = time.monotonic()
        if self.covered():
            self._light_rest_until = max(self._light_rest_until, now + self.LIGHT_AFTER_COVER_S)
        if now < self._light_rest_until or rect["w"] < 0.95 * rect["vw"]:
            return None
        try:
            data = self._screencast_frame(int(width), round(width * rect["vh"] / rect["vw"]))
            img = cv2.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv2.IMREAD_COLOR)
        except Exception as e:
            self._light_rest_until = time.monotonic() + self.LIGHT_REST_S
            log.warning("light capture failed (%s: %s): full-size pictures for %.0fs", type(e).__name__, e, self.LIGHT_REST_S)
            return None
        return None if img is None else cut(img, rect)

    def _screencast_frame(self, w, h):
        """start a screencast, take its first picture (sent at once, of a still page too), stop it."""
        if self._ws is None:
            self._connect()
        i, ws = next(self._ids), self._ws
        ws.send(json.dumps({"id": i, "method": "Page.startScreencast", "params": {
            "format": "jpeg", "quality": 95, "maxWidth": w, "maxHeight": h}}))
        try:
            end = time.monotonic() + self.LIGHT_WAIT_S
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    raise TimeoutError("no picture came")
                ws.settimeout(left)
                msg = json.loads(ws.recv())
                if msg.get("id") == i and "error" in msg:
                    raise RuntimeError(f"Page.startScreencast: {msg['error']}")
                if msg.get("method") == "Page.screencastFrame":
                    return msg["params"]["data"]
        finally:
            ws.settimeout(self.timeout)
            self.call("Page.stopScreencast")   # also skips pictures still on their way

    fade_in_s = 0.0   # live.py --fade-in-s: unmute by ramping the volume up over this many seconds (0 = at once)

    def hold_mute(self, on: bool):
        """on: the page silences itself the moment youtube tv unmutes (it does at every new ad in a break), instead of
        when the watchdog next looks. lets go by itself after HOLD_MUTE_S, so it is renewed while the cover is up and
        can't leave a tv silent when skipper has stopped."""
        self.eval(_HOLD_MUTE_JS % (int(HOLD_MUTE_S * 1000) if on else 0))

    def mute(self, on: bool):
        self.hold_mute(on)      # first: an unmute must not be undone by the hold
        if self.fade_in_s and self.fade_in_s > 0:
            self.eval(mute_js(on, self.fade_in_s))
        else:
            self.eval(f"document.querySelectorAll('video').forEach(v => v.muted = {'true' if on else 'false'})")


FADE_STEP_S = 0.05


def fade_levels(secs, step_s=FADE_STEP_S):
    """the volume ramp for --fade-in-s, as fractions of the person's own volume, one per step_s: rising, ending at
    exactly 1.0 (so the last step restores the volume bit for bit). squared: loudness follows volume roughly
    logarithmically, so a straight line would jump at the start and crawl at the end."""
    n = max(1, round(float(secs) / step_s))
    return [round((i / n) ** 2, 4) for i in range(1, n)] + [1.0]


# mute / unmute every <video> with the gentle sound return. args: on, levels, step ms.
#   on (cover up)  at once: a running ramp is stopped and each video gets the volume it had before the ramp back,
#                  then muted. so the next unmute ramps up to the person's volume again, never to a half-way one.
#   off (cover down)  each muted video: remember its volume, volume 0, unmute, then step through `levels` (fractions
#                  of the remembered volume) every step ms; the last step sets it back exactly. videos that were not
#                  muted are left as they are (no dip when the watchdog unmutes something already audible). a second
#                  unmute while a ramp runs does not restart it: newly muted videos join it, the rest go on.
# the ramp runs in the page (setInterval), so it needs one devtools call and goes on even if live.py stops.
HOLD_MUTE_S = 10.0
_HOLD_MUTE_JS = r"""((ms) => {
  const H = window.__adswapHold || (window.__adswapHold = {until: 0, on: false});
  H.until = ms ? Date.now() + ms : 0;
  if (H.on || !ms) return;
  H.on = true;
  const hush = e => { const v = e.target; if (Date.now() < H.until && v && v.tagName === 'VIDEO' && !v.muted) v.muted = true; };
  for (const k of ['volumechange', 'loadstart', 'loadedmetadata', 'play', 'playing']) document.addEventListener(k, hush, true);
})(%d)"""
_MUTE_FADE_JS = r"""((on, levels, stepMs) => {
  const F = window.__adswapFade || (window.__adswapFade = {timer: 0, vids: []});
  const vids = [...document.querySelectorAll('video')];
  if (on || !levels.length) {
    if (F.timer) { clearInterval(F.timer); F.timer = 0; }
    for (const v of F.vids) if (typeof v.__adswapVol === 'number') { v.volume = v.__adswapVol; delete v.__adswapVol; }
    F.vids = [];
    vids.forEach(v => { v.muted = on; });
    return 0;
  }
  for (const v of vids) {
    if (v.muted && typeof v.__adswapVol !== 'number') { v.__adswapVol = v.volume; v.volume = 0; F.vids.push(v); }
    v.muted = false;
  }
  if (F.timer || !F.vids.length) return F.vids.length;
  let i = 0;
  F.timer = setInterval(() => {
    const k = levels[Math.min(i++, levels.length - 1)], last = i >= levels.length;
    for (const v of F.vids) if (typeof v.__adswapVol === 'number') {
      v.volume = last ? v.__adswapVol : Math.min(1, v.__adswapVol * k);
      if (last) delete v.__adswapVol;
    }
    if (last) { clearInterval(F.timer); F.timer = 0; F.vids = []; }
  }, stepMs);
  return F.vids.length;
})(%s, %s, %d)"""


def mute_js(on, fade_in_s, step_s=FADE_STEP_S):
    """the page script for Browser.mute with a fade (see _MUTE_FADE_JS). muting never fades."""
    levels = [] if on else fade_levels(fade_in_s, step_s)
    return _MUTE_FADE_JS % ("true" if on else "false", json.dumps(levels), round(step_s * 1000))


def write_peek(path, img, quality=70):
    """opt-in (--peek): the latest frame as a small jpeg, for the cover's train-mode corner and the phone remote.
    keep it on a tmpfs ($XDG_RUNTIME_DIR): it is rewritten every second. never raises (the detector comes first)."""
    try:
        import cv2
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if ok:
            tmp = f"{path}.tmp"
            with open(tmp, "wb") as f:
                f.write(buf.tobytes())
            os.replace(tmp, path)
    except Exception as e:
        log.debug("peek write failed: %s", e)


class Backoff:
    """seconds to wait after the n-th failure in a row: base, 2*base, ... up to cap. ok() starts over."""

    def __init__(self, base=1.0, cap=15.0):
        self.base, self.cap, self.fails = base, cap, 0

    def fail(self):
        d = min(self.cap, self.base * 2 ** self.fails)
        self.fails += 1
        return d

    def ok(self):
        self.fails = 0


class Watchdog:
    """keeps the tab playing. call step() every couple of seconds; it
      - dismisses "are you still watching" prompts (allow-listed buttons only, see PROMPT_RULES),
      - reloads the tab if the video has not advanced for `frozen_s` while it is not paused (frozen / buffering
        forever), then restarts playback (on_ready) once the new video is there. repeated reloads back off: the
        wait doubles each time (up to 8x) until the video plays again,
      - keeps the tab's mute in line with `muted()` (a reload makes a fresh, unmuted <video>),
      - with `resume_paused_s`, presses play on a video that has been paused that long (collect: nobody is
        holding the remote; live leaves pauses alone since a pause may be on purpose).
    devtools errors are not caught here: the caller reconnects."""

    def __init__(self, browser, frozen_s=20.0, prompt_every=3.0, resume_paused_s=None, muted=None, on_ready=None,
                 rules=PROMPT_RULES, clock=time.monotonic):
        self.browser, self.frozen_s, self.prompt_every = browser, frozen_s, prompt_every
        self.resume_paused_s, self.muted, self.rules, self.clock = resume_paused_s, muted, rules, clock
        self.on_ready = on_ready or self._play
        self.recovering = False   # a reload is in flight: callers should not read "no video" as the end
        self._paused_since = None  # first time we saw it paused in the current pause (play() attempts don't reset it)
        self.reloads = 0          # reloads in a row without the video playing in between
        self._last_t = self._last_url = None
        self._progress_at = self._prompt_at = self._reload_at = self._paused_at = None

    def _play(self, browser):
        browser.eval(video_js("v.play()"))

    def _reload(self, now):
        self.reloads += 1
        log.error("video stuck at t=%s for %.0fs: reloading the tab (reload #%d)", self._last_t,
                  now - self._progress_at, self.reloads)
        self.browser.call("Page.reload")
        self.recovering, self._reload_at, self._progress_at, self._last_t = True, now, now, None

    def step(self, state=None):
        """one check; `state` = a fresh STATE_JS result if the caller already has one. returns the events
        (strings) for logging and tests."""
        now, ev = self.clock(), []
        if self._prompt_at is None or now - self._prompt_at >= self.prompt_every:
            self._prompt_at = now
            label = dismiss_prompt(self.browser, self.rules)
            if label:
                ev.append(f"prompt:{label}")
                self._progress_at, state = now, None  # it paused the video; the state we have is stale
                self.browser.eval(video_js("v.play()"))
        s = state if state is not None else self.browser.eval(STATE_JS) or {}
        if self._progress_at is None:
            self._progress_at = now
        if "t" not in s:  # no video (menu, loading, signed out): nothing to judge
            if self.recovering and now - self._reload_at > 60:
                self.recovering = False
            return ev
        if self.recovering:
            if s.get("rs", 0) >= 2:
                self.on_ready(self.browser)
                self.recovering, self._progress_at = False, now
                ev.append("ready")
            elif now - self._reload_at > 60:
                self.recovering = False  # gave up waiting; the frozen rule will try again, slower
            return ev
        if self.muted is not None and "muted" in s and bool(s["muted"]) != bool(self.muted()):
            self.browser.mute(bool(self.muted()))
            ev.append("mute")
        elif self.muted is not None and s.get("muted") and self.muted():
            hold = getattr(self.browser, "hold_mute", None)   # collect.py's wrapper has none and needs none
            if hold:
                hold(True)
        if s.get("ended"):  # an ended video is also paused: check this first, play() would restart it from 0:00
            self._progress_at, self._paused_at, self._paused_since = now, None, None
            return ev
        if s.get("paused"):
            self._progress_at = now
            self._paused_at = self._paused_at if self._paused_at is not None else now
            self._paused_since = self._paused_since if self._paused_since is not None else now
            if self.resume_paused_s is not None and now - self._paused_since >= max(60.0, 2 * self.frozen_s):
                self._paused_since = None  # play() keeps failing (error screen, stuck player): reload instead
                self._reload(now)
                ev.append("reload (stuck paused)")
                return ev
            if self.resume_paused_s is not None and now - self._paused_at >= self.resume_paused_s:
                self.browser.eval(video_js("v.play()"))
                self._paused_at = now
                ev.append("resume")
            return ev
        self._paused_at = self._paused_since = None
        t = s["t"]
        if self._last_t is None or abs(t - self._last_t) > 0.05 or s.get("url") != self._last_url:
            self._last_t, self._last_url, self._progress_at = t, s.get("url"), now
            if self._reload_at is None or now - self._reload_at > 60:
                self.reloads = 0  # it has been playing for a while since the last reload
            return ev
        if now - self._progress_at >= self.frozen_s * min(2 ** self.reloads, 8):
            self._reload(now)
            ev.append("reload")
        return ev


def browser_frames(browser: Browser, fps: float, width=640, watchdog=None, on_idle=None, clock=time.monotonic,
                   sleep=time.sleep):
    """sample ~fps frames/s from the tab, forever. no video (menu, loading, signed out) = no ticks. the
    watchdog (if any) is stepped every ~2 s. a lost devtools connection is retried with growing waits (1 s
    up to 15 s). `on_idle(t, secs_since_last_frame)` is called at least once a second, frames or not
    (live.py uses it to take the cover down when the frames stop)."""
    period, t0, next_t, last_err = 1.0 / fps, clock(), 0.0, ""
    last_frame, last_wd, backoff = 0.0, -1e9, Backoff()

    def nap(secs):  # sleep in slices of <= 1 s so on_idle keeps running
        end = clock() + secs
        while (left := end - clock()) > 0:
            sleep(min(left, 1.0))
            if on_idle:
                now = clock() - t0
                on_idle(now, now - last_frame)

    while True:
        t = clock() - t0
        if on_idle:
            on_idle(t, t - last_frame)
        if t < next_t:
            nap(min(next_t - t, 1.0))
            continue
        next_t = max(next_t + period, t + period / 2)
        try:
            if watchdog is not None and t - last_wd >= 2.0:
                last_wd = t
                for e in watchdog.step():
                    log.info("watchdog: %s", e)
            t_grab = time.perf_counter()
            img = browser.frame(width)
            browser.grab_ms = 1000 * (time.perf_counter() - t_grab)   # for nerd mode (adswap/nerd.py)
        except Exception as e:  # chromium restarting, tab navigating, connection dropped, ...
            msg = f"{type(e).__name__}: {e}"
            delay = backoff.fail()
            if msg != last_err:
                log.error("devtools failed (%s), retrying in %.0fs", msg, delay)
                last_err = msg
            nap(delay)
            continue
        if backoff.fails:
            log.info("devtools: back after %d failed tries", backoff.fails)
        backoff.ok()
        last_err = ""
        if img is not None:
            last_frame = clock() - t0
            yield last_frame, img


class Cover:
    """drives cover.py (a separate process holding the overlay) and the tab's mute."""

    def __init__(self, image, browser: Browser | None = None, os_mute=False, sink=sink_mute, cover_args=()):
        self.browser, self.os_mute, self.sink = browser, os_mute, sink
        self.proc = subprocess.Popen([sys.executable, "-m", "adswap.cover", image, *cover_args], env=session_env(),
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        line = self.proc.stdout.readline()
        if "ready" not in line:
            raise RuntimeError(f"cover.py did not start (exit {self.proc.poll()})")

    def _set(self, up: bool):
        t = time.monotonic()
        ok = True
        try:
            if self.proc.poll() is not None:
                raise RuntimeError("cover.py exited")
            self.proc.send_signal(signal.SIGUSR1 if up else signal.SIGUSR2)
        except Exception as e:
            log.error("cover %s failed: %s", "up" if up else "down", e)
            # a dead overlay process is already 'down': taking the cover down is done once the sound is back
            ok = not up and self.proc.poll() is not None
        # sound back is always attempted, even when the overlay is gone (else the game stays muted, live-readiness #1).
        # muting only follows a cover that actually went up (no point muting a game with no picture over it).
        if self.browser is not None and (ok or not up):
            try:
                self.browser.mute(up)
            except Exception as e:  # the overlay is what counts; the watchdog fixes the mute when devtools is back
                log.warning("mute %s failed: %s", up, e)
        if getattr(self, "os_mute", False) and (ok or not up):
            try:
                self.sink(up)
            except Exception as e:
                log.warning("os mute %s failed: %s", up, e)
        return ok, time.monotonic() - t

    def to_pi(self):  # same names as cec.py, so live.Actuator can drive either
        return self._set(True)

    def relayout(self):
        """the screen changed size (display.DisplayGuard): cover.py rebuilds its overlay (SIGHUP)."""
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGHUP)

    def to_tv(self):
        return self._set(False)

    def close(self):
        """overlay down, sound back, then stop cover.py (never leave the tv stuck on the image)."""
        try:
            self._set(False)  # even if cover.py already died: the sound must come back
        finally:
            if self.proc.poll() is None:
                self.proc.terminate()


def main(argv=None):
    """  python3 -m adswap.player chromium          start chromium and wait for it (the systemd unit runs this)
      python3 -m adswap.player state             print the <video> state
      python3 -m adswap.player prompt [--click]  look for the "still watching" prompt; says what it would click"""
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    cmd = argv[0] if argv else ""
    if cmd == "chromium":
        sys.exit(run_chromium())
    if cmd == "state":
        print(Browser().eval(STATE_JS))
    elif cmd == "prompt":
        print(dismiss_prompt(Browser(), dry="--click" not in argv))
    else:
        sys.exit(main.__doc__)


if __name__ == "__main__":
    main()
