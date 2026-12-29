"""keep the tv output at one mode (opt-in, live.py --pin-output 1920x1080@60).

the recurring glitch it fixes: the tv re-sends its EDID (input switch, cec, the tv waking, a power blip) and the
compositor puts the pi's hdmi back on the tv's preferred mode, 3840x2160. nothing in the box noticed, so:
  - the picture drops from hd: at 4k the 1/s devtools grab of the video drops ~10 frames a second in bursts
    (docs/lead-handoff.md), and youtube tv's abr answers dropped frames by stepping down to 720p / 480p.
  - the cover was sized once at startup, so it filled a quarter of a 4k screen.
  - chromium's page stayed laid out 3840 wide after a mode change back to 1080p.
the fix used to be by hand (wlr-randr, cover restart, a window-refit script) and boot_fix.sh only checked
once, 5 minutes after boot. this checks every `every` seconds from live.py's on_idle and, when the mode is off:
  1. puts the output back on the pinned mode (wlr-randr --output X --mode WxH@R --scale 1),
  2. refits chromium's window: normal -> output size -> fullscreen (what refit_window.py did, over devtools),
  3. tells cover.py to rebuild its overlay for the new geometry (SIGHUP; cover.py also does it on its own),
  4. puts the mouse pointer back in the corner: a mode change leaves it in the middle of the picture.
it never raises into the tv loop: any failure is logged (rate-limited) and tried again on the next check.
"""
import json
import logging
import re
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("adswap.display")
FULLSCREEN_EVERY_S = 30.0


def parse_mode(text):
    """'1920x1080' or '1920x1080@60' -> (1920, 1080, 60.0 or None)."""
    m = re.fullmatch(r"\s*(\d+)x(\d+)(?:@([\d.]+)(?:hz)?)?\s*", text.lower())
    if not m:
        raise ValueError(f"bad mode {text!r}, want WIDTHxHEIGHT[@HZ]")
    return int(m.group(1)), int(m.group(2)), float(m.group(3)) if m.group(3) else None


def current_mode(output):
    """(w, h, refresh) of a wlr-randr --json output entry, None if it is off or has no current mode."""
    if not output.get("enabled", True):
        return None
    for m in output.get("modes", []):
        if m.get("current"):
            return int(m["width"]), int(m["height"]), float(m.get("refresh") or 0.0)
    return None


def mode_ok(cur, want, tol=1.0):
    if cur is None:
        return False
    w, h, hz = want
    return cur[0] == w and cur[1] == h and (hz is None or abs(cur[2] - hz) <= tol)


def mode_arg(want):
    w, h, hz = want
    return f"{w}x{h}" + (f"@{hz:g}" if hz else "")


def park_pointer(env=None):
    """the pointer out of the picture (pi/park_pointer.py). a real mouse still brings it back."""
    subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "park_pointer.py")], capture_output=True, timeout=5, env=env)


class DisplayGuard:
    """step idle(t, since) often (live.py's on_idle chain); it only looks every `every` seconds."""

    def __init__(self, mode, output=None, browser=None, cover=None, every=5.0, run=subprocess.run, env=None,
                 clock=time.monotonic, park=None):
        self.want = parse_mode(mode) if isinstance(mode, str) else mode
        self.output, self.browser, self.cover, self.every = output, browser, cover, every
        self.run, self.env, self.clock, self.park = run, env, clock, park
        self._next = 0.0
        self._next_full = 0.0
        self._last_err = None
        self.fixes = 0

    def _randr(self, *args):
        return self.run(["wlr-randr", *args], capture_output=True, text=True, timeout=5, env=self.env)

    def outputs(self):
        r = self._randr("--json")
        if r.returncode != 0:
            raise RuntimeError(f"wlr-randr --json exit {r.returncode}: {(r.stderr or '').strip()[:200]}")
        return json.loads(r.stdout)

    def _pick(self, outs):
        if self.output:
            return next((o for o in outs if o.get("name") == self.output), None)
        hdmi = [o for o in outs if o.get("name", "").startswith("HDMI") and o.get("enabled", True)]
        return hdmi[0] if hdmi else next((o for o in outs if o.get("enabled", True)), None)

    def check(self):
        """one look. returns 'ok', 'fixed', 'no-output' (tv off / unplugged: leave it) or raises."""
        out = self._pick(self.outputs())
        if out is None:
            return "no-output"
        cur = current_mode(out)
        if cur is None:   # an output the compositor turned off (tv in standby): nothing to pin until it is back
            return "no-output"
        if mode_ok(cur, self.want):
            return "refit" if self.ensure_fullscreen() else "ok"
        name = out["name"]
        log.warning("display: %s is at %dx%d@%.2f, want %s: putting it back", name, cur[0], cur[1], cur[2],
                    mode_arg(self.want))
        r = self._randr("--output", name, "--mode", mode_arg(self.want), "--scale", "1")
        if r.returncode != 0:
            raise RuntimeError(f"wlr-randr --mode exit {r.returncode}: {(r.stderr or '').strip()[:200]}")
        self.fixes += 1
        self.refit_browser()
        self.relayout_cover()
        if self.park:
            try:
                self.park(self.env)
            except Exception as e:
                log.warning("display: parking the pointer failed: %s", e)
        return "fixed"

    def refit_browser(self):
        """chromium keeps the old page width after a mode change unless its window is cycled (refit_window.py)."""
        if self.browser is None:
            return
        w, h, _ = self.want
        try:
            win = self.browser.call("Browser.getWindowForTarget")["windowId"]
            for bounds in ({"windowState": "normal"}, {"left": 0, "top": 0, "width": w, "height": h},
                           {"windowState": "fullscreen"}):
                self.browser.call("Browser.setWindowBounds", windowId=win, bounds=bounds)
        except Exception as e:
            log.warning("display: chromium window refit failed: %s", e)

    def ensure_fullscreen(self):
        """--start-fullscreen doesn't always stick on a first start: put the tv's window back in full screen, or its
        tabs and the desktop's bar stay on the tv. looked at every FULLSCREEN_EVERY_S. True if it had to act."""
        if self.browser is None or self.clock() < self._next_full:
            return False
        self._next_full = self.clock() + FULLSCREEN_EVERY_S
        win = self.browser.call("Browser.getWindowForTarget")
        state = win.get("bounds", {}).get("windowState")
        if state in (None, "fullscreen"):
            return False
        log.warning("display: chromium's window is %s, putting it in full screen", state)
        if state != "normal":   # chromium only goes maximized / minimized -> fullscreen through normal
            self.browser.call("Browser.setWindowBounds", windowId=win["windowId"], bounds={"windowState": "normal"})
        self.browser.call("Browser.setWindowBounds", windowId=win["windowId"], bounds={"windowState": "fullscreen"})
        return True

    def relayout_cover(self):
        fn = getattr(self.cover, "relayout", None)
        if fn is None:
            return
        try:
            fn()
        except Exception as e:
            log.warning("display: cover relayout failed: %s", e)

    def idle(self, t=None, since=None):
        now = self.clock()
        if now < self._next:
            return
        self._next = now + self.every
        try:
            self.check()
            self._last_err = None
        except Exception as e:   # never into the tv loop
            msg = str(e)
            if msg != self._last_err:
                log.error("display check failed: %s", msg)
            self._last_err = msg
